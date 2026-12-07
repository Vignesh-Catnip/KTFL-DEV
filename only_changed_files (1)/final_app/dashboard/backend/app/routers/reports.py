"""SAP Exception tab + Dashboard (Power BI / built-in charts) data.

SAP exception = any invoice the MIRO robot could not post (FAILED / UNKNOWN / REVIEW) plus invoices that SAP says are
ALREADY entered ("Check if invoice already entered under journal entry ..."), kept here for tracking.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..models import Invoice, Job, User
from ..security import current_user
from ..services.validate import exception_type
from ..services.workflow import duplicate_journal
from .common import csv_response, invoice_row

router = APIRouter(prefix="/api", tags=["reports"])

SAP_EXC_STATUSES = ("FAILED", "UNKNOWN", "REVIEW")
KIND_LABEL = {
    "ALREADY_POSTED": "Already posted in SAP",
    "SAP_ERROR": "SAP posting error",
    "SAVE_UNKNOWN": "Result unknown - check SAP",
    "DATA_REVIEW": "Robot review (data differs from SAP)",
}


def _kind(inv: Invoice) -> str:
    if duplicate_journal(inv):
        return "ALREADY_POSTED"
    if inv.miro_status == "FAILED":
        return "SAP_ERROR"
    if inv.miro_status == "UNKNOWN":
        return "SAVE_UNKNOWN"
    return "DATA_REVIEW"


def _exception_row(inv: Invoice) -> dict:
    r = invoice_row(inv)
    k = _kind(inv)
    dup = duplicate_journal(inv)
    msg = (inv.miro_message or "").strip()
    r.update({
        "kind": k, "kind_label": KIND_LABEL[k], "sap_message": msg,
        "reason": msg or KIND_LABEL[k],
        "existing_journal": dup[0] if dup else None, "existing_year": dup[1] if dup else None,
        "requeueable": k != "ALREADY_POSTED",
    })
    return r


def _sap_exception_invoices(db: Session) -> list[Invoice]:
    return list(db.scalars(select(Invoice).where(Invoice.miro_status.in_(SAP_EXC_STATUSES))
                           .order_by(Invoice.miro_updated_at.desc().nullslast(), Invoice.id.desc()).limit(5000)))


@router.get("/sap-exceptions")
def sap_exceptions(kind: str | None = None, db: Session = Depends(get_db), _: User = Depends(current_user)):
    rows = [_exception_row(i) for i in _sap_exception_invoices(db)]
    counts = dict(Counter(r["kind"] for r in rows))
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    return {"total": len(rows), "counts": counts, "labels": KIND_LABEL, "items": rows[:1000]}


@router.get("/sap-exceptions/export.csv")
def sap_exceptions_csv(kind: str | None = None, db: Session = Depends(get_db), _: User = Depends(current_user)):
    rows = [_exception_row(i) for i in _sap_exception_invoices(db)]
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    return csv_response("sap_exceptions.csv",
                        ["Id", "Invoice", "Vendor", "PO", "GRN", "Plant", "Total", "Posting status", "Exception type",
                         "SAP message", "Existing journal entry", "Year", "Attempts", "Updated"],
                        [[r["id"], r["invoice_number"], r["vendor"], r["po_number"], r["grn_number"], r["plant_code"],
                          r["total"], r["miro_status"], r["kind_label"], r["sap_message"], r["existing_journal"],
                          r["existing_year"], r["miro_attempts"], r["miro_updated_at"]] for r in rows])


# ------------------------------------------------------------------ Dashboard
PERIODS = {"day": 30, "week": 12, "month": 12, "year": 5}


def _bucket_start(d: date, period: str) -> date:
    if period == "day":
        return d
    if period == "week":
        return d - timedelta(days=d.weekday())
    if period == "month":
        return d.replace(day=1)
    return d.replace(month=1, day=1)


def _next(d: date, period: str) -> date:
    if period == "day":
        return d + timedelta(days=1)
    if period == "week":
        return d + timedelta(days=7)
    if period == "month":
        return (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return d.replace(year=d.year + 1)


def _label(d: date, period: str) -> str:
    if period == "day":
        return d.strftime("%d %b")
    if period == "week":
        return d.strftime("%d %b")
    if period == "month":
        return d.strftime("%b %y")
    return str(d.year)


def _buckets(period: str, today: date) -> list[date]:
    n = PERIODS[period]
    cur = _bucket_start(today, period)
    out = [cur]
    while len(out) < n:
        if period == "day":
            cur = cur - timedelta(days=1)
        elif period == "week":
            cur = cur - timedelta(days=7)
        elif period == "month":
            cur = (cur - timedelta(days=1)).replace(day=1)
        else:
            cur = cur.replace(year=cur.year - 1)
        out.append(cur)
    return sorted(out)


def _d(x: datetime | None) -> date | None:
    if x is None:
        return None
    return (x if x.tzinfo else x.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).date()


def _window(db: Session, period: str):
    today = datetime.now(timezone.utc).date()
    buckets = _buckets(period if period in PERIODS else "day", today)
    start = buckets[0]
    cutoff = datetime(start.year, start.month, start.day, tzinfo=timezone.utc)
    invs = list(db.scalars(select(Invoice).where(Invoice.created_at >= cutoff).order_by(Invoice.id)))
    dup_jobs = list(db.scalars(select(Job).where(Job.status == "DUPLICATE", Job.created_at >= cutoff)))
    return buckets, invs, dup_jobs


def _is_dup(inv: Invoice) -> bool:
    return duplicate_journal(inv) is not None


@router.get("/dashboard/summary")
def dashboard_summary(period: str = Query("day"), db: Session = Depends(get_db), _: User = Depends(current_user)):
    period = period if period in PERIODS else "day"
    buckets, invs, dup_jobs = _window(db, period)
    idx = {b: n for n, b in enumerate(buckets)}
    n = len(buckets)
    series = {k: [0] * n for k in ("processed", "posted", "mismatched", "duplicate")}
    value = [0.0] * n

    def put(key: str, when: date | None, amt: int = 1) -> None:
        if when is None:
            return
        b = _bucket_start(when, period)
        if b in idx:
            series[key][idx[b]] += amt

    status_split: Counter = Counter()
    reasons: Counter = Counter()
    for i in invs:
        put("processed", _d(i.created_at))
        if i.miro_status == "POSTED":
            when = _d(i.miro_updated_at) or _d(i.created_at)
            put("posted", when)
            if when is not None and _bucket_start(when, period) in idx:
                value[idx[_bucket_start(when, period)]] += float(i.total or 0)
            status_split["Posted"] += 1
        elif _is_dup(i):
            status_split["Already in SAP (duplicate)"] += 1
        elif i.miro_status in SAP_EXC_STATUSES:
            status_split["SAP exception"] += 1
        elif i.queue == "BLOCKED":
            status_split["Blocked"] += 1
        elif i.queue == "RECONCILE":
            status_split["Reconciliation"] += 1
        else:
            status_split["Matched - waiting for SAP"] += 1
        if i.queue in ("RECONCILE", "BLOCKED"):
            put("mismatched", _d(i.created_at))
            reasons[exception_type(i.issues or []) or "Other"] += 1
        if _is_dup(i):
            put("duplicate", _d(i.miro_updated_at) or _d(i.created_at))
    for j in dup_jobs:                                   # the same PDF dropped again
        put("duplicate", _d(j.created_at))

    kpi = {
        "processed": len(invs),
        "posted": sum(1 for i in invs if i.miro_status == "POSTED"),
        "mismatched": sum(1 for i in invs if i.queue in ("RECONCILE", "BLOCKED")),
        "duplicate": sum(1 for i in invs if _is_dup(i)) + len(dup_jobs),
    }
    labels = [_label(b, period) for b in buckets]
    return {
        "period": period, "labels": labels, "kpi": kpi, "series": series,
        "value_posted": [round(v, 2) for v in value],
        "status_split": [{"label": k, "count": v} for k, v in status_split.most_common()],
        "reasons": [{"label": k, "count": v} for k, v in reasons.most_common(8)],
        "powerbi_url": get_settings().powerbi_embed_url or None,
        "from": buckets[0].isoformat(),
    }


@router.get("/dashboard/export.csv")
def dashboard_export(period: str = Query("day"), db: Session = Depends(get_db), _: User = Depends(current_user)):
    """One row per invoice of the period - the same data the Power BI report reads."""
    period = period if period in PERIODS else "day"
    _, invs, _ = _window(db, period)
    rows = []
    for i in invs:
        k = _kind(i) if (i.miro_status in SAP_EXC_STATUSES) else ""
        rows.append([i.id, i.invoice_number, i.vendor, i.plant_code, i.po_number, i.grn_number, i.total,
                     i.queue, i.miro_status or "", k, i.miro_doc_number or "", getattr(i, "miro_journal_number", "") or "",
                     (i.created_at.date().isoformat() if i.created_at else ""),
                     (i.miro_updated_at.date().isoformat() if i.miro_updated_at else "")])
    return csv_response(f"dashboard_{period}.csv",
                        ["Id", "Invoice", "Vendor", "Plant", "PO", "GRN", "Total", "Queue", "SAP status",
                         "SAP exception type", "SAP document", "Journal entry", "Created", "Posted/updated"], rows)
