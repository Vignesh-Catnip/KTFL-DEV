"""Requirements round: GRN fallback from SQL (unique / ambiguous / none), one final status, file locks,
success only with a confirmed SAP document."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from sqlalchemy import text

from app.config import reset_settings_cache
from app.models import Invoice, Job
from app.services import workflow
from app.services.final_status import final_status
from app.services.pipeline import check_against_sap
from app.services.compare import build_compare
from tests.conftest import make_sap

PO = "5100001234"


def seed(conn, grns: dict):
    """grns = {GRN: [(item_text, qty, amount), ...]}  - all for PO 5100001234, plant 2021"""
    conn.execute(text("INSERT INTO dbo.EKKO VALUES ('150', :po, '0000070042', 'INR', '20260710', '2000')"), {"po": PO})
    n = 0
    for grn, rows in grns.items():
        for item, q, a in rows:
            n += 1
            p = f"{n * 10:05d}"
            conn.execute(text("INSERT INTO dbo.EKPO VALUES ('150', :po, :p, :t, :m, '2021', '73269099', :q, 'NOS', :r, 1, :a, :a, 'I3', '')"),
                         {"po": PO, "p": p, "t": item, "m": item, "q": q, "r": a / q, "a": a})
            conn.execute(text("INSERT INTO dbo.MSEG VALUES ('150', :g, '2026', :z, '101', :po, :p, '0000070042', '2021', :q, 'NOS', :q, 'NOS', :a, 'INR', 'I3', 'X', '20260805', :txt, '', '')"),
                         {"g": grn, "z": f"{n:04d}", "po": PO, "p": p, "q": q, "a": a, "txt": item})


def header(grn=""):
    return {"invoice_number": "", "invoice_date": "05.08.2026", "po_number": PO, "po_numbers_printed": [PO], "grn_number": grn,
            "plant_code": "", "vendor_code": "", "vendor": "V", "gstin": "27ABRPI9475K1ZQ", "subtotal": 1000.0, "total": 1180.0,
            "tax": 180.0, "cgst": 90.0, "sgst": 90.0, "igst": 0.0, "hsn_sac": "73269099", "currency": "INR",
            "gst_percent": 18.0, "field_sources": {"grn_number": "VISION"} if grn else {}, "issues": [], "confidence": 90}


LINE = [{"item": "FLOW SPLITTER", "quantity": 10.0, "uom": "NOS", "rate": 100.0, "amount": 1000.0, "hsn_sac": "73269099"}]


def run(db, grns):
    gw = make_sap(seed=lambda c: seed(c, grns))
    h = header()
    check_against_sap(db, h, [dict(l) for l in LINE], gw)
    return h


def codes(h):
    return {i["code"] for i in h.get("issues", [])}


def test_grn_missing_one_match_in_sql_is_filled_and_marked_as_sql(db):
    h = run(db, {"5000000001": [("FLOW SPLITTER", 10, 1000)]})
    assert h["grn_number"] == "5000000001" and h["field_sources"]["grn_number"].startswith("SAP")
    assert "MISSING_GRN" not in codes(h) and "GRN_AMBIGUOUS" not in codes(h)


def test_grn_missing_several_equal_matches_is_not_guessed_and_goes_to_review(db):
    h = run(db, {"5000000001": [("FLOW SPLITTER", 10, 1000)], "5000000002": [("FLOW SPLITTER", 10, 1000)]})
    assert h["grn_number"] == "" and sorted(h["grn_ambiguous"]) == ["5000000001", "5000000002"]
    assert "GRN_AMBIGUOUS" in codes(h) and "MISSING_GRN" not in codes(h)
    assert h["queue"] == "RECONCILE"                      # REVIEW, not blocked, not matched


def test_grn_missing_clearly_best_of_several_is_taken(db):
    h = run(db, {"5000000001": [("FLOW SPLITTER", 10, 1000)], "5000000002": [("OTHER THING", 3, 77)]})
    assert h["grn_number"] == "5000000001" and not h["grn_ambiguous"]


def test_grn_missing_and_nothing_in_sql_stays_empty_and_needs_review(db):
    h = run(db, {})
    assert h["grn_number"] == "" and "MISSING_GRN" in codes(h) and h["queue"] in ("BLOCKED", "RECONCILE")   # follows the existing review workflow


def test_grn_read_from_invoice_is_kept_and_shown_as_extracted(db):
    gw = make_sap(seed=lambda c: seed(c, {"5000000001": [("FLOW SPLITTER", 10, 1000)]}))
    h = header("5000000001")
    check_against_sap(db, h, [dict(l) for l in LINE], gw)
    assert h["grn_number"] == "5000000001" and h["field_sources"]["grn_number"] == "VISION"


@pytest.mark.parametrize("src,grn,ambiguous,expected", [
    ("VISION", "5000000001", False, "BOTH"),
    ("SAP_MSEG", "5000000001", False, "SQL_FALLBACK"),
    ("SAP_SUFFIX", "5000000001", False, "SQL_FALLBACK"),
    ("MANUAL", "5000000001", False, "MANUAL"),
    ("", "", True, "AMBIGUOUS"),
    ("", "", False, "NONE"),
])
def test_compare_states_never_show_sql_as_invoice(src, grn, ambiguous, expected):
    inv = Invoice(filename="x.pdf", grn_number=grn, grn_in_sap=bool(grn), field_sources={"grn_number": src},
                  sap_snapshot={"grn": grn}, issues=[{"code": "GRN_AMBIGUOUS", "severity": "RECON"}] if ambiguous else [],
                  subtotal=0, total=0)
    inv.lines = []
    row = next(r for r in build_compare(inv)["rows"] if r["field"] == "grn_number")
    assert row["note"] == "GRN_STATE:" + expected
    assert row["invoice"] == grn                          # the field IS populated; the source is stated by the state


# ---------------------------------------------------------------------------------- one final status
def J(**k):
    return Job(filename="a.pdf", stored_path="x", **k)


def I(**k):
    return Invoice(filename="a.pdf", subtotal=0, total=0, **k)


@pytest.mark.parametrize("job,inv,code", [
    (J(status="DONE"), I(miro_status="POSTED", miro_doc_number="5105600001"), "POSTED"),
    (J(status="DONE"), I(miro_status="POSTED", miro_doc_number=""), "SAP_UNKNOWN"),       # never success without a document number
    (J(status="DONE"), I(miro_status="PARKED", miro_doc_number="1900000001"), "PARKED"),
    (J(status="DONE"), I(miro_status="FAILED", queue="MATCHED"), "SAP_ERROR"),
    (J(status="DONE"), I(miro_status="REVIEW", queue="MATCHED"), "SAP_ERROR"),
    (J(status="DONE"), I(miro_status="UNKNOWN", queue="MATCHED"), "SAP_UNKNOWN"),
    (J(status="DONE", folder_path="/x/exception/po_series_mismatch/a.pdf"), None, "EXCEPTION"),
    (J(status="EXCEPTION"), None, "EXCEPTION"),
    (J(status="FAILED", error="Ollama empty response"), None, "OCR_ERROR"),
    (J(status="DUPLICATE"), None, "OCR_ERROR"),
    (J(status="DONE"), I(queue="BLOCKED"), "OCR_ERROR"),
    (J(status="DONE"), I(queue="MATCHED", miro_status="IN_PROGRESS"), "SAP_IN_PROGRESS"),
    (J(status="RUNNING", stage="Reading"), None, "EXTRACTING"),
    (J(status="QUEUED"), None, "QUEUED"),
    (J(status="DONE"), I(queue="RECONCILE"), "REVIEW"),
    (J(status="DONE"), I(queue="MATCHED"), "READY"),
    # priority: a SAP error outranks an old extraction state; a SAP result outranks everything
    (J(status="DONE", folder_path="/x/exception/grn_date_exception/a.pdf"), I(miro_status="FAILED", queue="MATCHED"), "SAP_ERROR"),
])
def test_one_final_status_with_clear_priority(job, inv, code):
    assert final_status(job, inv)["code"] == code


# ---------------------------------------------------------------------------------- file locks / success only when confirmed
@pytest.fixture
def fl(tmp_path, monkeypatch, engine):
    inp = tmp_path / "input"
    inp.mkdir()
    monkeypatch.setenv("WATCH_FOLDER", str(inp))
    reset_settings_cache()
    workflow.ensure_folders()
    monkeypatch.setattr(workflow, "MOVE_WAIT", 0.01)
    yield tmp_path
    reset_settings_cache()


def test_locked_file_is_retried_then_moved(fl, monkeypatch):
    src = fl / "processing" / "a.pdf"
    src.write_bytes(b"%PDF")
    real, calls = shutil.move, {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("file in use")
        return real(a, b)
    monkeypatch.setattr(shutil, "move", flaky)
    assert workflow.move(src, fl / "exception" / "sap_error").name == "a.pdf" and calls["n"] == 3


def test_permanently_locked_file_is_logged_not_fatal_and_stays_findable(fl, db, monkeypatch):
    src = fl / "processing" / "a.pdf"
    src.write_bytes(b"%PDF")
    inv = Invoice(filename="a.pdf", subtotal=0, total=0, status="MATCHED", queue="MATCHED", miro_status="FAILED")
    db.add(inv)
    db.commit()
    job = Job(filename="a.pdf", stored_path=str(src), folder_path=str(src), status="DONE", invoice_id=inv.id)
    db.add(job)
    db.commit()
    monkeypatch.setattr(shutil, "move", lambda a, b: (_ for _ in ()).throw(PermissionError("locked")))
    assert workflow.safe(workflow.place_failed, job) is False          # no exception escapes
    assert workflow.sweep() == 0 and src.is_file()                     # still there, nothing lost, nothing marked done
    monkeypatch.undo()
    monkeypatch.setattr(workflow, "MOVE_WAIT", 0.01)
    assert workflow.sweep() == 1 and (fl / "exception" / "sap_error" / "a.pdf").is_file()


def test_failed_extraction_file_left_behind_is_moved_by_the_sweep(fl, db):
    src = fl / "processing" / "bad.pdf"
    src.write_bytes(b"x")
    db.add(Job(filename="bad.pdf", stored_path=str(src), folder_path=str(src), status="FAILED", error="boom"))
    db.commit()
    assert workflow.sweep() == 1 and (fl / "exception" / "ocr_error" / "bad.pdf").is_file() and not src.exists()


def test_posted_without_a_sap_document_number_is_not_success(fl, db):
    src = fl / "processing" / "p.pdf"
    src.write_bytes(b"x")
    inv = Invoice(filename="p.pdf", subtotal=0, total=0, status="MATCHED", queue="MATCHED", miro_status="POSTED", miro_doc_number="")
    db.add(inv)
    db.commit()
    db.add(Job(filename="p.pdf", stored_path=str(src), folder_path=str(src), status="DONE", invoice_id=inv.id))
    db.commit()
    workflow.sweep()
    assert (fl / "exception" / "sap_error" / "p.pdf").is_file() and not list((fl / "output").iterdir())


# ---------------------------------------------------------------------------------- already posted in SAP -> JN_ name
MSG = "[tax code] SAP error: Check if invoice already entered under journal entry 2729005026 2027 [failed again after 1 retry]"


def _failed(db, fl, name="Kalyani inv (1).pdf", msg=MSG, grn="5000432568", where="processing"):
    src = fl / where / name
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"%PDF")
    inv = Invoice(filename=name, subtotal=0, total=0, status="MATCHED", queue="MATCHED", miro_status="FAILED",
                  miro_message=msg, grn_number=grn)
    db.add(inv)
    db.commit()
    db.add(Job(filename=name, stored_path=str(src), folder_path=str(src), status="DONE", invoice_id=inv.id))
    db.commit()
    return inv, src


def test_already_entered_in_sap_is_renamed_with_journal_and_grn(fl, db):
    _failed(db, fl)
    workflow.sweep()
    names = [p.name for p in (fl / "exception" / "sap_error").iterdir()]
    assert names == ["JN_2729005026 2027_GRN_5000432568_Kalyani inv (1).pdf"]
    assert workflow.sweep() == 0                              # not renamed twice


def test_file_already_sitting_in_sap_error_is_renamed_in_place(fl, db):
    _failed(db, fl, name="old.pdf", where="exception/sap_error")
    assert workflow.sweep() == 1
    assert [p.name for p in (fl / "exception" / "sap_error").iterdir()] == ["JN_2729005026 2027_GRN_5000432568_old.pdf"]


def test_other_sap_errors_keep_their_name(fl, db):
    _failed(db, fl, name="x.pdf", msg="[simulate] SAP error: Balance is not zero")
    workflow.sweep()
    assert [p.name for p in (fl / "exception" / "sap_error").iterdir()] == ["x.pdf"]


def test_missing_grn_and_png_extension(fl, db):
    _failed(db, fl, name="scan.PNG", grn="")
    workflow.sweep()
    assert [p.name for p in (fl / "exception" / "sap_error").iterdir()] == ["JN_2729005026 2027_GRN_NOGRN_scan.PNG"]


def test_requeue_gives_the_original_name_back(fl, db):
    inv, _ = _failed(db, fl)
    workflow.sweep()
    inv.miro_status, inv.miro_message = None, None
    db.commit()
    workflow.sweep()
    assert [p.name for p in (fl / "processing").iterdir()] == ["Kalyani inv (1).pdf"]


def test_posted_file_is_named_with_journal_entry_number():
    from pathlib import Path
    from types import SimpleNamespace as NS
    from app.services.workflow import final_name
    cur = Path("x.pdf")
    inv = NS(miro_doc_number="5100205724", miro_journal_number="2728005645", miro_message="", grn_number="5000346407", invoice_number="I")
    assert final_name(inv, cur) == "5000346407_2728005645_invoice.pdf"
    inv = NS(miro_doc_number="5100205724", miro_journal_number=None,
             miro_message="Invoice document 5100205724 was posted (Journal Entry: 2728005645)", grn_number="5000346407", invoice_number="I")
    assert final_name(inv, cur) == "5000346407_2728005645_invoice.pdf"          # from the message
    inv = NS(miro_doc_number="5100205724", miro_journal_number=None, miro_message="posted", grn_number="G1", invoice_number="I")
    assert final_name(inv, cur) == "G1_5100205724_invoice.pdf"                    # nothing captured -> document no
