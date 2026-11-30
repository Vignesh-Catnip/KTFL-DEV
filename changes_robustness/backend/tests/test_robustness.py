"""Worst-case behaviour: folders / file names, restart and refresh while extracting or while the robot works,
SAP / robot failures, stuck states. Fast tests - no PDF extraction, the robot process is a tiny fake."""
from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

from app.config import get_settings, reset_settings_cache
from app.models import AuditLog, Invoice, Job, RobotRun
from app.services import robot, worker, workflow

PDF = b"%PDF-1.4\n%fake\n"


# ------------------------------------------------------------------------------------------ helpers
@pytest.fixture
def fl(tmp_path, monkeypatch, engine):
    """Folder workflow switched on: input/ (watch folder) + processing/ output/ exception/ next to it."""
    inp = tmp_path / "input"
    inp.mkdir()
    monkeypatch.setenv("WATCH_FOLDER", str(inp))
    reset_settings_cache()
    workflow.ensure_folders()
    yield {"input": inp, "processing": tmp_path / "processing", "output": tmp_path / "output",
           "exception": tmp_path / "exception", "root": tmp_path}
    reset_settings_cache()


def pdf(path: Path, data: bytes = PDF) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def mk_invoice(db, n="INV-1", grn="5000000001", po="5100000001", miro=None, queue="MATCHED", doc=None):
    inv = Invoice(filename=f"{n}.pdf", invoice_number=n, po_number=po, grn_number=grn, status="MATCHED",
                  queue=queue, subtotal=100.0, total=118.0, miro_status=miro, miro_doc_number=doc)
    db.add(inv)
    db.commit()
    return inv


def mk_job(db, inv, path: Path, status="DONE"):
    j = Job(filename=path.name, stored_path=str(path), folder_path=str(path), status=status, invoice_id=inv.id,
            queue=inv.queue)
    db.add(j)
    db.commit()
    return j


# ------------------------------------------------------------------------------------------ naming / folders
def test_move_never_overwrites_even_in_the_same_second(fl):
    dest = fl["exception"] / "ocr_error"
    names = []
    for i in range(4):
        src = pdf(fl["processing"] / "same.pdf", f"%PDF-{i}".encode())
        names.append(workflow.move(src, dest).name)
    assert len(set(names)) == 4                                   # nothing overwritten
    assert sorted(p.read_bytes() for p in dest.iterdir()) == sorted(f"%PDF-{i}".encode() for i in range(4))


@pytest.mark.parametrize("name", ["inv 1 (copy).pdf", "RÉSUMÉ-ñ.pdf", "a" * 120 + ".pdf", "428-26-27.PDF", "x.y.z.pdf"])
def test_odd_file_names_keep_their_name_in_exception_folders(fl, db, name):
    inv = mk_invoice(db)
    p = pdf(fl["processing"] / name)
    job = mk_job(db, inv, p)
    workflow.place_exception(job, "po_series_mismatch")
    assert (fl["exception"] / "po_series_mismatch" / name).is_file() and not p.exists()
    assert job.folder_path.endswith(name)


@pytest.mark.parametrize("reason, folder", [
    ("po_series_mismatch", "po_series_mismatch"),
    ("grn_date_cutoff", "grn_date_exception"),
    ("sac_99", "ocr_error"),
    ("anything_new", "ocr_error"),          # an unknown reason must still end in a folder
])
def test_every_exception_reason_ends_in_a_folder(fl, db, reason, folder):
    inv = mk_invoice(db)
    p = pdf(fl["processing"] / "e.pdf")
    job = mk_job(db, inv, p)
    workflow.place_exception(job, reason)
    assert (fl["exception"] / folder / "e.pdf").is_file()
    assert not any(fl["processing"].iterdir())


def test_all_exception_subfolders_exist_up_front(fl):
    for sub in ("ocr_error", "sap_error", "po_series_mismatch", "grn_date_exception"):
        assert (fl["exception"] / sub).is_dir()


def test_browser_upload_joins_the_folder_workflow(fl, db, tmp_path):
    src = pdf(tmp_path / "tmp_upload.pdf")
    job = worker.enqueue(db, src, "inv 7 (1).pdf", "UPLOAD", "admin")
    assert job.folder_path and Path(job.folder_path) == fl["processing"] / "inv 7 (1).pdf"
    assert Path(job.folder_path).is_file() and Path(job.stored_path).is_file()
    # a second upload with the same name never replaces the first
    job2 = worker.enqueue(db, src, "inv 7 (1).pdf", "UPLOAD", "admin")
    assert job2.folder_path != job.folder_path and Path(job.folder_path).is_file() and Path(job2.folder_path).is_file()
    workflow.place_exception(job, "grn_date_cutoff")
    assert (fl["exception"] / "grn_date_exception" / "inv 7 (1).pdf").is_file()
    assert Path(job.stored_path).is_file()                        # the copy used for a retry is still there


def test_upload_without_folder_workflow_still_works(db, engine, tmp_path, monkeypatch):
    monkeypatch.setenv("WATCH_FOLDER", "")
    reset_settings_cache()
    job = worker.enqueue(db, pdf(tmp_path / "t.pdf"), "x.pdf", "UPLOAD", "admin")
    assert job.folder_path is None and Path(job.stored_path).is_file()


def test_retry_of_a_failed_job_survives_a_missing_upload_copy(fl, db):
    """used to raise KeyError('error')"""
    inv = mk_invoice(db)
    lost = fl["exception"] / "ocr_error" / "lost.pdf"
    pdf(lost)
    job = Job(filename="lost.pdf", stored_path=str(fl["root"] / "gone" / "lost.pdf"), folder_path=str(lost),
              status="FAILED", error="boom")
    db.add(job)
    db.commit()
    worker.re_enqueue_failed(db, job.id, "admin")
    db.refresh(job)
    assert job.status == "QUEUED" and Path(job.stored_path).is_file()


# ------------------------------------------------------------------------------------------ sweep (robot result -> folder)
def test_sweep_follows_the_robot_result(fl, db):
    posted = mk_invoice(db, "P", grn="5000000111", miro="POSTED", doc="5105600123")
    failed = mk_invoice(db, "F", miro="FAILED")
    review = mk_invoice(db, "R", miro="REVIEW")
    unknown = mk_invoice(db, "U", miro="UNKNOWN")
    busy = mk_invoice(db, "B", miro="IN_PROGRESS")
    checked = mk_invoice(db, "C", miro="CHECKED")
    jobs = {i.invoice_number: mk_job(db, i, pdf(fl["processing"] / f"{i.invoice_number}.pdf"))
            for i in (posted, failed, review, unknown, busy, checked)}
    assert workflow.sweep() == 4
    assert (fl["output"] / "5000000111_5105600123_invoice.pdf").is_file()                       # renamed
    for n in ("F", "R", "U"):
        assert (fl["exception"] / "sap_error" / f"{n}.pdf").is_file()                           # original name kept
    assert (fl["processing"] / "B.pdf").is_file() and (fl["processing"] / "C.pdf").is_file()    # untouched
    assert workflow.sweep() == 0                                                                 # idempotent
    db.expire_all()
    assert db.get(Job, jobs["P"].id).folder_path.endswith("5000000111_5105600123_invoice.pdf")


def test_failed_then_re_queued_then_posted_walks_through_the_folders(fl, db):
    inv = mk_invoice(db, "W", grn="5000000222", miro="FAILED")
    job = mk_job(db, inv, pdf(fl["processing"] / "W.pdf"))
    workflow.sweep()
    assert (fl["exception"] / "sap_error" / "W.pdf").is_file()
    inv.miro_status = None                                        # dashboard "Re-queue"
    db.commit()
    workflow.sweep()
    assert (fl["processing"] / "W.pdf").is_file()                 # back, waiting for the robot
    inv.miro_status, inv.miro_doc_number = "POSTED", "5105699999"
    db.commit()
    workflow.sweep()
    assert (fl["output"] / "5000000222_5105699999_invoice.pdf").is_file()
    assert not any(fl["processing"].iterdir()) and not any((fl["exception"] / "sap_error").iterdir())


def test_two_posted_invoices_with_the_same_name_do_not_overwrite(fl, db):
    a = mk_invoice(db, "A", grn="5000000333", miro="POSTED", doc="5105600001")
    b = mk_invoice(db, "B", grn="5000000333", miro="POSTED", doc="5105600001")
    mk_job(db, a, pdf(fl["processing"] / "a.pdf", b"%PDF-a"))
    mk_job(db, b, pdf(fl["processing"] / "b.pdf", b"%PDF-b"))
    assert workflow.sweep() == 2
    assert sorted(p.read_bytes() for p in fl["output"].iterdir()) == [b"%PDF-a", b"%PDF-b"]


def test_sweep_ignores_a_file_that_is_gone(fl, db):
    inv = mk_invoice(db, "G", miro="POSTED", doc="1")
    job = mk_job(db, inv, fl["processing"] / "nothing.pdf")
    assert workflow.sweep() == 0 and job.id


# ------------------------------------------------------------------------------------------ stuck invoices
def test_in_progress_without_a_robot_becomes_unknown_never_retried(db):
    stuck = mk_invoice(db, "S", miro="IN_PROGRESS")
    other = mk_invoice(db, "O", miro="FAILED")
    assert robot.recover_in_progress(db, "Robot stopped") == 1
    db.refresh(stuck)
    db.refresh(other)
    assert stuck.miro_status == "UNKNOWN" and "check in SAP" in stuck.miro_message and other.miro_status == "FAILED"
    assert db.query(AuditLog).filter(AuditLog.action == "MIRO_UNKNOWN", AuditLog.invoice_id == stuck.id).count() == 1
    assert robot.recover_in_progress(db, "again") == 0            # idempotent


def test_dashboard_restart_recovers_stuck_invoices_and_runs(db, monkeypatch):
    monkeypatch.setenv("ROBOT_ENABLED", "false")
    reset_settings_cache()
    stuck = mk_invoice(db, "S", miro="IN_PROGRESS")
    db.add(RobotRun(status="RUNNING", trigger="MANUAL"))
    j = Job(filename="x.pdf", stored_path="x", status="RUNNING")
    db.add(j)
    db.commit()
    robot.start()
    worker_start_requeue = db.query(Job).filter(Job.status == "RUNNING").count()
    db.expire_all()
    assert db.query(RobotRun).one().status == "INTERRUPTED"
    assert db.get(Invoice, stuck.id).miro_status == "UNKNOWN"
    robot.stop()
    assert worker_start_requeue == 1                              # (extraction jobs are re-queued by worker.start())


def test_extraction_jobs_interrupted_by_a_restart_go_back_to_the_queue(db, monkeypatch):
    monkeypatch.setattr(worker, "_loop", lambda: None)            # only the start-up re-queue is under test
    j = Job(filename="x.pdf", stored_path="x", status="RUNNING")
    db.add(j)
    db.commit()
    worker.start()
    worker.stop()
    db.expire_all()
    assert db.get(Job, j.id).status == "QUEUED"


# ------------------------------------------------------------------------------------------ robot process: crash, hang, stop
@pytest.fixture
def fake_robot(tmp_path, monkeypatch, engine):
    """ROBOT_PYTHON points to a tiny script whose behaviour the test chooses with FAKE_ROBOT."""
    root = tmp_path / "robot"
    (root / "tasks").mkdir(parents=True)
    (root / "tasks" / "miro_posting.robot").write_text("*** Tasks ***\n")
    py = tmp_path / "fakepy.sh"
    py.write_text("#!/bin/sh\ncase \"$FAKE_ROBOT\" in\n"
                  "  ok) echo robot ok; exit 0;;\n"
                  "  fail) echo boom; exit 2;;\n"
                  "  silent) sleep 120;;\n"
                  "  busy) i=0; while [ $i -lt 40 ]; do echo tick; sleep 1; i=$((i+1)); done; exit 0;;\n"
                  "esac\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    for k, v in {"ROBOT_ENABLED": "true", "ROBOT_DIR": str(root), "ROBOT_PYTHON": str(py), "ROBOT_MODE": "POST",
                 "ROBOT_LOG_DIR": str(tmp_path / "runs"), "ROBOT_AUTO_RUN": "false"}.items():
        monkeypatch.setenv(k, v)
    reset_settings_cache()
    robot._fail_streak, robot._backoff_until = 0, 0.0
    yield monkeypatch
    robot.stop_current()
    deadline = time.time() + 10
    while robot._running_id is not None and time.time() < deadline:
        time.sleep(0.1)
    robot._fail_streak, robot._backoff_until = 0, 0.0
    reset_settings_cache()


def wait_idle(timeout=40):
    deadline = time.time() + timeout
    while robot._running_id is not None and time.time() < deadline:
        time.sleep(0.2)
    assert robot._running_id is None, "robot run did not finish"


def last_run(db):
    db.expire_all()
    return db.query(RobotRun).order_by(RobotRun.id.desc()).first()


def test_robot_crash_is_recorded_and_cut_off_invoice_becomes_unknown(fake_robot, db):
    fake_robot.setenv("FAKE_ROBOT", "fail")
    stuck = mk_invoice(db, "S", miro="IN_PROGRESS")               # the robot died after claiming it
    assert robot.trigger("t", "MANUAL")["started"]
    wait_idle()
    run = last_run(db)
    assert run.status == "FAILED" and run.exit_code == 2
    db.expire_all()
    assert db.get(Invoice, stuck.id).miro_status == "UNKNOWN"


def test_robot_that_hangs_is_stopped_by_the_stall_watchdog(fake_robot, db):
    fake_robot.setenv("FAKE_ROBOT", "silent")
    get_settings().robot_stall_minutes = 0.04                      # ~2.4 s without any output
    t0 = time.time()
    assert robot.trigger("t", "MANUAL")["started"]
    wait_idle()
    run = last_run(db)
    assert run.status == "TIMEOUT" and "printed nothing" in run.error and time.time() - t0 < 30


def test_a_busy_robot_that_keeps_printing_is_not_killed(fake_robot, db):
    fake_robot.setenv("FAKE_ROBOT", "busy")
    get_settings().robot_stall_minutes = 0.05                      # 3 s - the robot prints every second
    assert robot.trigger("t", "MANUAL")["started"]
    wait_idle(60)
    assert last_run(db).status == "DONE"


def test_stop_button_stops_the_robot_and_says_so(fake_robot, db):
    fake_robot.setenv("FAKE_ROBOT", "silent")
    assert robot.trigger("t", "MANUAL")["started"]
    time.sleep(0.5)
    assert robot.stop_current() is True
    wait_idle()
    run = last_run(db)
    assert run.status != "DONE" and run.error == "Stopped from the dashboard"
    assert robot.stop_current() is False                           # nothing left to stop


def test_a_second_start_while_running_is_queued_not_run_in_parallel(fake_robot, db):
    fake_robot.setenv("FAKE_ROBOT", "busy")
    assert robot.trigger("a", "MANUAL")["started"]
    r2 = robot.trigger("b", "MANUAL")
    r3 = robot.trigger("c", "REQUEUE", requeue_invoice_id=5)
    assert not r2["started"] and r2["queued"] and not r3["started"] and r3["queued"]
    assert db.query(RobotRun).count() == 1                         # one process, one SAP session
    for _ in range(4):                                             # the queued request runs next - stop that too
        robot.stop_current()
        time.sleep(1.5)
    wait_idle(60)


def test_repeated_do_nothing_failures_back_off_automatic_starts_only(fake_robot, db):
    fake_robot.setenv("FAKE_ROBOT", "fail")
    for _ in range(3):
        assert robot.trigger("t", "MANUAL")["started"]
        wait_idle()
    assert robot._fail_streak >= 3 and robot._backoff_until > time.time() + 60
    assert robot.status()["backoff_in"] > 0
    fake_robot.setenv("FAKE_ROBOT", "ok")
    assert robot.trigger("t", "MANUAL")["started"]                 # "Run robot now" is never blocked
    wait_idle()
    assert robot._fail_streak == 0 and robot._backoff_until == 0


def test_robot_run_ends_with_the_pdfs_in_the_right_folders(fake_robot, db, fl):
    """the sweep right after a run: no need to wait for the next watcher tick"""
    fake_robot.setenv("FAKE_ROBOT", "ok")
    reset_settings_cache()
    inv = mk_invoice(db, "OK1", grn="5000000444", miro="POSTED", doc="5105611111")
    mk_job(db, inv, pdf(fl["processing"] / "ok1.pdf"))
    assert robot.trigger("t", "MANUAL")["started"]
    wait_idle()
    assert (fl["output"] / "5000000444_5105611111_invoice.pdf").is_file()


def _sleeper():
    return subprocess.Popen(["sleep", "30"])


def test_robot_of_a_previous_dashboard_process_blocks_a_second_one(fake_robot, db):
    fake_robot.setenv("FAKE_ROBOT", "ok")
    orphan = _sleeper()
    try:
        robot._pid_file().parent.mkdir(parents=True, exist_ok=True)
        robot._pid_file().write_text(str(orphan.pid))
        r = robot.trigger("t", "MANUAL")
        assert not r["started"] and r["queued"] and "still working" in r["reason"]
        assert db.query(RobotRun).count() == 0
        orphan.kill()
        orphan.wait()
        assert robot.trigger("t", "MANUAL")["started"]            # orphan gone -> free again
        wait_idle()
    finally:
        orphan.kill()


def test_start_does_not_touch_invoices_while_an_orphan_robot_still_works(fake_robot, db):
    orphan = _sleeper()
    try:
        robot._pid_file().parent.mkdir(parents=True, exist_ok=True)
        robot._pid_file().write_text(str(orphan.pid))
        busy = mk_invoice(db, "B", miro="IN_PROGRESS")            # that robot is really posting it right now
        robot.start()
        robot.stop()
        db.expire_all()
        assert db.get(Invoice, busy.id).miro_status == "IN_PROGRESS"
    finally:
        orphan.kill()


# ------------------------------------------------------------------------------------------ DATALAKE (SQL Server) down while extracting
def test_datalake_down_does_not_lose_the_invoice_or_mark_it_matched(db):
    from app.services.pipeline import check_against_sap

    class Down:
        grn_types = ("101", "105")
        client = "150"

        def rows(self, *a, **k):
            raise ConnectionError("SQL Server is not reachable")

        def mandt(self, alias):
            return ""

        def hsn_columns(self):
            return {"MSEG": [], "EKPO": [], "MARC": []}

    h = {"invoice_number": "X1", "po_number": "5100000001", "grn_number": "5000000001", "plant_code": "", "vendor_code": "",
         "subtotal": 100.0, "total": 118.0, "tax": 18.0, "cgst": 9.0, "sgst": 9.0, "igst": 0.0, "gstin": "", "hsn_sac": "7318",
         "field_sources": {}, "issues": [], "currency": "INR", "invoice_date": "01.08.2026", "vendor": "V"}
    try:
        notes = check_against_sap(db, h, [], Down())
    except Exception as exc:                                       # must never escape: the invoice would be lost
        pytest.fail(f"DATALAKE outage escaped as {type(exc).__name__}: {exc}")
    assert h.get("sap_checked") is False
    assert any("SAP lookup error" in n for n in notes)
    assert h.get("queue") != "MATCHED"                             # unchecked invoices must not go to the robot


# ------------------------------------------------------------------------------------------ dashboard actions during a run
def test_requeue_is_refused_while_the_robot_is_posting_or_after_posting(engine, db):
    from fastapi.testclient import TestClient
    from app.main import create_app
    with TestClient(create_app()) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": "admin-pass-1"})
        c.headers["Authorization"] = "Bearer " + r.json()["token"]
        for st in ("IN_PROGRESS", "POSTED", "PARKED", "UNKNOWN", None):
            inv = mk_invoice(db, f"Q-{st}", miro=st)
            assert c.post(f"/api/posting/{inv.id}/requeue").status_code == 409, st
        assert c.post("/api/posting/999999/requeue").status_code == 404
