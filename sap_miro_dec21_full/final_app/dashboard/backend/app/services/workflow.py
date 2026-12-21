"""PDF folder workflow - every invoice PDF moves through these folders:

    invoices/
      1. input/           Drop PDFs here (WATCH_FOLDER points here)
      2. processing/      File lives here from extraction start until SAP post:
                            - while OCR extraction runs
                            - MATCHED (waiting for robot)
                            - RECONCILE (waiting for manual fix)
      3. output/          ONLY successfully posted invoices land here.
                          File is renamed on arrival (once): <GRN>_<Journal>_<InvoiceNo>.pdf
      4. exception/
            ocr_error/    Any extraction failure (OCR/VLM error, duplicate, service PO, corrupt PDF)
            sap_error/    Any SAP / robot failure (ABAP error, already posted, tax code error, etc.)
            po_series_mismatch/  PO is not a 51 / 61 series PO (service PO 81/82/83 or any other series)
            grn_date_exception/  GRN date is after GRN_CUTOFF_DATE (temporary rule)
            currency_exception/  invoice currency is not INR
            doc_type_exception/  PO purchase document type (EKKO.BSART) is not in the confirmed list / cannot be read
            doc_type_pending/    PO purchase document type is pending (yellow in the business list)
            ekbe_reversal_exception/  EKBE shows the GRN / Service Entry Sheet reversed (LFBNR twice, BWART 102, other BELNR)

Rules:
  - Rename happens ONLY in output/ after a successful SAP post
  - exception/ files keep their original filename always
  - processing/ files keep their original filename always
  - input/ → processing/ on extraction start (no rename)
  - processing/ → output/ only after robot posts successfully (with rename)
  - processing/ → exception/sap_error/ if robot hits any SAP error
  - processing/ → exception/ocr_error/ if extraction fails or invoice is BLOCKED
"""
from __future__ import annotations

import logging
import re
import shutil
import threading
import time
from pathlib import Path

from sqlalchemy import select

from ..config import get_settings
from ..database import session_factory
from ..models import Invoice, Job

log = logging.getLogger("clearmatch.workflow")

# pipeline exception reason -> sub-folder of exception/ (anything else goes to ocr_error)
EXCEPTION_SUBFOLDERS = {
    "po_series_mismatch": "po_series_mismatch",
    "grn_date_cutoff": "grn_date_exception",
    "currency_not_inr": "currency_exception",            # invoice currency is not INR
    "po_doc_type_not_allowed": "doc_type_exception",     # EKKO.BSART not in the confirmed document type list
    "po_doc_type_unreadable": "doc_type_exception",      # EKKO.BSART could not be read (PO not in EKKO)
    "po_doc_type_pending": "doc_type_pending",           # EKKO.BSART is in the list but unconfirmed (yellow)
    "ekbe_reversal": "ekbe_reversal_exception",          # EKBE: same reference twice in LFBNR with BWART 102 / BELNR other than the GRN
}


MOVE_ATTEMPTS = 4
MOVE_WAIT = 0.5


def safe(fn, job, *args) -> bool:
    """Run one placement function; a file that cannot be moved is logged and left for the next sweep -
    it must never break the job / robot run or make an invoice look finished."""
    try:
        fn(job, *args)
        return True
    except OSError as exc:
        log.error("could not move the PDF of job %s (%s): %s - will retry on the next sweep",
                  getattr(job, "id", "?"), getattr(job, "filename", "?"), exc)
        return False


def folders() -> dict[str, Path | None]:
    cfg = get_settings()
    if not cfg.watch_folder:
        return {k: None for k in ("input", "processing", "output", "exception")}
    inp = Path(cfg.watch_folder)   # invoices/input/
    base = inp.parent              # invoices/
    return {
        "input":      inp,
        "processing": base / "processing",
        "output":     base / "output",
        "exception":  base / "exception",
    }


def ensure_folders() -> None:
    """Create all folders and known sub-folders upfront."""
    f = folders()
    for p in f.values():
        if p is not None:
            p.mkdir(parents=True, exist_ok=True)
    exc = f.get("exception")
    if exc:
        (exc / "ocr_error").mkdir(parents=True, exist_ok=True)
        (exc / "sap_error").mkdir(parents=True, exist_ok=True)
        for sub in EXCEPTION_SUBFOLDERS.values():
            (exc / sub).mkdir(parents=True, exist_ok=True)


def unique_target(dest_dir: Path, name: str) -> Path:
    """dest_dir/name; when that exists a timestamp (and a counter) is put in front - nothing is ever overwritten."""
    target = dest_dir / name
    n = 0
    while target.exists():
        n += 1
        target = dest_dir / (f"{int(time.time())}_{name}" if n == 1 else f"{int(time.time())}_{n}_{name}")
    return target


def move(src: Path | str | None, dest_dir: Path, new_name: str | None = None) -> Path | None:
    """Move (and optionally rename) a file into dest_dir.
    Never overwrites - a clash gets a timestamp prefix. Returns the new path."""
    if not src:
        return None
    src = Path(src)
    if not src.is_file():
        return None
    name = new_name or src.name
    if src.parent.resolve() == dest_dir.resolve() and src.name == name:
        return src
    dest_dir.mkdir(parents=True, exist_ok=True)
    last: Exception | None = None
    for attempt in range(MOVE_ATTEMPTS):                     # a locked file (antivirus, preview, SAP) is usually free a moment later
        try:
            target = unique_target(dest_dir, name)
            shutil.move(str(src), str(target))
            return target
        except OSError as exc:                               # PermissionError / file in use
            last = exc
            log.warning("move of %s failed (%s) - attempt %s/%s", src.name, exc, attempt + 1, MOVE_ATTEMPTS)
            time.sleep(MOVE_WAIT)
    assert last is not None
    raise last


def copy_into(src: Path | str, dest_dir: Path, name: str) -> Path:
    """Copy (the source stays) a file into dest_dir under its own name; never overwrites."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = unique_target(dest_dir, name)
    shutil.copyfile(str(src), str(target))
    return target


_JOURNAL_NO_RE = re.compile(r"journal\s*(?:entry)?\s*(?:no\.?|number|nr\.?)?\s*[:#]?\s*(\d{6,12})", re.I)
_sweep_lock = threading.RLock()          # the watcher and the post-run sweep must never rename the same file together


def journal_number(inv: Invoice) -> str:
    """The SAP journal entry number of a posted invoice ('' when none was captured).
    The SAP document number is NEVER used for a file name."""
    jn = (getattr(inv, "miro_journal_number", None) or "").strip()
    if not jn:
        m = _JOURNAL_NO_RE.search(inv.miro_message or "")
        jn = m.group(1) if m else ""
    return jn


def final_name(inv: Invoice, current: Path) -> str | None:
    """Name of a posted invoice: <GRN>_<SAP journal entry no>_<invoice no>.pdf   e.g. 123456_2728005640_INV001.pdf
    None = no journal entry number known -> the file is NOT renamed (never a document-number name).
    Used ONLY when moving to output/ after a successful SAP post."""
    jn = journal_number(inv)
    if not jn:
        return None
    safe = lambda v: "".join(c if c.isalnum() or c in "-." else "-" for c in v.strip())   # noqa: E731
    grn = safe(inv.grn_number or "") or "NOGRN"
    num = safe(inv.invoice_number or "") or safe(current.stem)
    return f"{grn}_{safe(jn)}_{num}{current.suffix.lower() or '.pdf'}"


_JOURNAL_RE = re.compile(r"journal\s+entry\s+(\d{6,})\s+(\d{4})", re.I)


_JN_PREFIX = re.compile(r"^JN_\d+ \d{4}_GRN_[A-Za-z0-9]+_")


def duplicate_journal(inv: Invoice) -> tuple[str, str] | None:
    """SAP said 'Check if invoice already entered under journal entry 2729005026 2027' -> ('2729005026', '2027')."""
    m = _JOURNAL_RE.search(inv.miro_message or "")
    return (m.group(1), m.group(2)) if m else None


def sap_error_name(inv: Invoice, current: Path) -> str | None:
    """The invoice is already in SAP: JN_<journal> <year>_GRN_<GRN>_<original name>.<ext>  (None = keep the name)."""
    jn = duplicate_journal(inv)
    if not jn or current.name.upper().startswith("JN_"):
        return None
    grn = "".join(c for c in (inv.grn_number or "") if c.isalnum()) or "NOGRN"
    return f"JN_{jn[0]} {jn[1]}_GRN_{grn}_{current.name}"


# ------------------------------------------------------------------ placement rules

def place_after_extraction(job: Job, outcome: str, queue: str | None) -> None:
    """Extraction finished:
       CREATED + MATCHED / RECONCILE → processing/   (stays here until robot posts)
       CREATED + BLOCKED             → exception/ocr_error/  (mandatory data missing)
       DUPLICATE                     → exception/ocr_error/  (already extracted)
    File is NOT renamed."""
    f = folders()
    if f["input"] is None or not job.folder_path:
        return
    if outcome == "DUPLICATE" or queue == "BLOCKED":
        dest = f["exception"] / "ocr_error"
    else:
        dest = f["processing"]   # MATCHED / RECONCILE stay in processing until posted
    new = move(job.folder_path, dest)
    if new:
        job.folder_path = str(new)


def place_failed(job: Job) -> None:
    """Extraction completely failed (OCR/VLM error, corrupt PDF, timeout, etc.):
       → exception/ocr_error/  (no rename)"""
    f = folders()
    if f["input"] is None or not job.folder_path:
        return
    new = move(job.folder_path, f["exception"] / "ocr_error")
    if new:
        job.folder_path = str(new)


def place_exception(job: Job, reason: str) -> None:
    """Pipeline exception:
       PO not 51/61 series  → exception/po_series_mismatch/
       GRN date > cutoff    → exception/grn_date_exception/
       SAC 99xx / other     → exception/ocr_error/   (no rename)"""
    f = folders()
    if f["input"] is None or not job.folder_path:
        return
    new = move(job.folder_path, f["exception"] / EXCEPTION_SUBFOLDERS.get(reason, "ocr_error"))
    if new:
        job.folder_path = str(new)


def _first_rename(job: Job, cur: Path) -> bool:
    """A posted PDF is renamed ONCE: only while it still carries the name it came in with (job.filename), or the
    name it had when it was moved into processing. Anything else was renamed already - leave it."""
    if cur.name == (job.filename or cur.name) or cur.name == Path(job.stored_path or "").name:
        return True
    return not re.match(r"^[^_]+_\d{6,12}_", cur.name)            # not already <GRN>_<journal>_<invoice>


def place_posted(job: Job, inv: Invoice) -> None:
    """Robot successfully posted invoice in SAP:
       processing/ → output/ with rename to <GRN>_<Journal>_<InvoiceNo>.pdf"""
    f = folders()
    if f["input"] is None or not job.folder_path:
        return
    with _sweep_lock:
        cur = Path(job.folder_path)
        if not cur.is_file() or _inside(cur, f["output"]):
            return                                                  # already placed (and renamed) once
        name = final_name(inv, cur) if _first_rename(job, cur) else None
        new = move(cur, f["output"], name)
        if new:
            job.folder_path = str(new)
            log.info("Posted invoice %s moved to output: %s", inv.id, new)
        if name is None:
            log.warning("Posted invoice %s: no SAP journal entry number captured - PDF kept its name", inv.id)


def place_posted_by_id(inv) -> None:
    """Called by the robot after a successful SAP post.
    Finds the job by invoice id and moves the PDF to output/ with rename."""
    f = folders()
    if f["input"] is None:
        return
    with session_factory()() as db:
        from sqlalchemy import select as _select
        from ..models import Job as _Job
        job = db.scalar(_select(_Job).where(_Job.invoice_id == inv.id).order_by(_Job.id.desc()).limit(1))
        if job and job.folder_path:
            with _sweep_lock:
                cur = Path(job.folder_path)
                if cur.is_file() and not _inside(cur, f["output"]):
                    name = final_name(inv, cur) if _first_rename(job, cur) else None
                    new = move(cur, f["output"], name)
                    if new:
                        job.folder_path = str(new)
                        db.commit()
                        log.info("Posted invoice %s → output/%s", inv.id, new.name)


def place_sap_error(job: Job) -> None:
    """Robot hit a SAP error (ABAP, already posted, tax code, any SAP issue):
       processing/ → exception/sap_error/  (no rename)"""
    f = folders()
    if f["input"] is None or not job.folder_path:
        return
    new = move(job.folder_path, f["exception"] / "sap_error")
    if new:
        job.folder_path = str(new)


def move_to_sap_error(inv: Invoice, reason: str = "sap_error") -> None:
    """Called by the robot integration when a SAP error occurs.
    Moves the invoice PDF from wherever it is to exception/sap_error/. No rename."""
    f = folders()
    if f["input"] is None:
        return
    with session_factory()() as db:
        from sqlalchemy import select as _select
        from ..models import Job as _Job
        job = db.scalar(_select(_Job).where(_Job.invoice_id == inv.id).order_by(_Job.id.desc()).limit(1))
        if job and job.folder_path:
            cur = Path(job.folder_path)
            if cur.is_file():
                new = move(cur, f["exception"] / "sap_error")
                if new:
                    job.folder_path = str(new)
                    db.commit()
                    log.info("Invoice %s PDF → exception/sap_error (%s): %s", inv.id, reason, new)


def _inside(p: Path, base: Path | None) -> bool:
    if base is None:
        return False
    try:
        p.resolve().relative_to(base.resolve())
        return True
    except (ValueError, OSError):
        return False


def sweep() -> int:
    with _sweep_lock:
        return _sweep()


def _sweep() -> int:
    """Called periodically by the watcher and after every robot run. The folders follow the dashboard / robot result:
       POSTED / PARKED            -> output/  (renamed once: <GRN>_<Journal>_<InvoiceNo>.pdf), from wherever the file is
       FAILED / REVIEW / UNKNOWN  -> exception/sap_error/   (the robot hit a SAP / data problem)
       re-queued (no MIRO status) -> back to processing/ when the file is in exception/sap_error/
    Returns the number of files moved."""
    f = folders()
    if f["input"] is None:
        return 0
    sap_err = f["exception"] / "sap_error" if f["exception"] else None
    moved = 0
    with session_factory()() as db:
        rows = db.execute(
            select(Job, Invoice)
            .join(Invoice, Invoice.id == Job.invoice_id)
            .where(Job.folder_path.is_not(None), Job.status == "DONE")
        ).all()
        for job, inv in rows:
            cur = Path(job.folder_path)
            if not cur.is_file():
                continue
            st = inv.miro_status or ""
            target, name = None, None
            if st in ("POSTED", "PARKED") and not (inv.miro_doc_number or "").strip():
                if sap_err is not None and not _inside(cur, sap_err):     # success is only real with a SAP document number
                    target = sap_err
            elif st in ("POSTED", "PARKED"):
                if not _inside(cur, f["output"]):
                    target = f["output"]
                    name = final_name(inv, cur) if _first_rename(job, cur) else None
                elif cur.name == (job.filename or "") and final_name(inv, cur):
                    target, name = cur.parent, final_name(inv, cur)   # posted before the journal entry was known: rename it once now
            elif st in ("FAILED", "REVIEW", "UNKNOWN"):
                if sap_err is not None:
                    new_name = sap_error_name(inv, cur)               # already posted in SAP -> JN_<journal>_GRN_<grn>_<name>
                    if not _inside(cur, sap_err):
                        target, name = sap_err, new_name
                    elif new_name:                                    # already in sap_error under its old name -> rename there
                        target, name = cur.parent, new_name
            elif st == "" and _inside(cur, sap_err) and inv.queue in ("MATCHED", "RECONCILE"):
                target = f["processing"]
                clean = _JN_PREFIX.sub("", cur.name)                  # back in the queue under its original name
                name = clean if clean != cur.name else None
            if target is None:
                continue
            try:
                new = move(cur, target, name)
                if new:
                    job.folder_path = str(new)
                    moved += 1
            except OSError:
                log.info("could not move %s - will retry", cur.name)
        # extraction failed but the file could not be moved at the time (locked) -> try again
        ocr_err = f["exception"] / "ocr_error" if f["exception"] else None
        if ocr_err is not None:
            for job in db.scalars(select(Job).where(Job.folder_path.is_not(None), Job.status == "FAILED")):
                cur = Path(job.folder_path)
                if cur.is_file() and not _inside(cur, f["exception"]):
                    try:
                        new = move(cur, ocr_err)
                        if new:
                            job.folder_path = str(new)
                            moved += 1
                    except OSError:
                        log.info("could not move %s - will retry", cur.name)
        db.commit()
    return moved
