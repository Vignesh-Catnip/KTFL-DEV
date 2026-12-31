"""
Robot Framework keyword library for KTFL MIRO posting.

Used by tasks/miro_posting.robot. Each keyword is one business step, so the Robot log
shows exactly where an invoice stopped.
"""
from __future__ import annotations

import functools
import time
import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from robot.api import logger                       # noqa: E402
from robot.api.deco import keyword, library        # noqa: E402

from miro.config import load_config                # noqa: E402
from miro.db import MiroDb                         # noqa: E402
from miro.matching import (MiroDataError, extra_charges, extract_journal_number, is_duplicate_message, is_service, is_subcontract, plan_hsn, plan_selection,   # noqa: E402
                           wht_type, with_default_hsn)   # noqa: E402
from miro.miro_screen import MiroScreen, connect_sap       # noqa: E402
from miro.sapgui import (SapError, SapLogonError, SapTimeoutError, SapWatchdog, dismiss_crash_dialogs, kill_sap,   # noqa: E402
                         sap_not_responding)


def _track(fn):
    """Remember what kind of error a keyword raised, so Record Failure can classify it."""
    @functools.wraps(fn)
    def wrapper(self, *a, **kw):
        try:
            return fn(self, *a, **kw)
        except MiroDataError:
            self._error_kind = "DATA"
            raise
        except SapError as exc:
            self._error_kind = self._error_kind if self._error_kind == "SAVE" else "SAP"
            if isinstance(exc, SapTimeoutError):
                self._sap_timeout = True                 # the session is not usable any more -> recover before anything else
            raise
        except Exception as exc:
            if self._error_kind != "SAVE":
                self._error_kind = "TECH"
            logger.debug(traceback.format_exc())
            # a raw COM error ("(613, 'SAP Frontend Server', 'The method got an invalid argument.')") says nothing about
            # WHERE it happened: name the step and the last things the robot did, so the error in the dashboard is usable
            if type(exc).__name__ == "com_error":
                try:
                    dup = self.miro.already_entered_message() if self.miro else ""
                except Exception:
                    dup = ""
                if dup:                                  # SAP choked on a screen that shows 'already entered' -> it IS a duplicate
                    self._error_kind = "DATA"
                    raise MiroDataError(f"SAP duplicate-invoice: {dup}") from exc
                last = []
                try:
                    last = list(self.miro.log[-4:]) if self.miro else []
                except Exception:
                    pass
                where = fn.__name__.replace("_", " ")
                msg = (f"Step '{where}': SAP rejected a call (COM error {getattr(exc, 'hresult', '')} / "
                       f"{(exc.args[2][2] if len(exc.args) > 2 and exc.args[2] else exc)}). "
                       f"Last actions: {' | '.join(str(x) for x in last) or 'n/a'}")
                if self._error_kind != "SAVE":
                    self._error_kind = "SAP"
                raise SapError(msg) from exc
            raise
    return wrapper


@library(scope="SUITE", auto_keywords=False)
class MiroLibrary:

    def __init__(self):
        self.cfg = None
        self.db: MiroDb | None = None
        self.sap = None
        self.miro: MiroScreen | None = None
        self._error_kind = ""
        self._no_retry = False
        self._sap_timeout = False
        self._plan = None
        self._done: set = set()             # (id, updated_at) already taken in this run - never twice
        self._started = time.time()
        self._run_stats = {"CHECKED": 0, "PARKED": 0, "POSTED": 0, "REVIEW": 0,
                           "FAILED": 0, "UNKNOWN": 0, "SKIPPED": 0}

    # ================================================================ setup
    @keyword("Initialize MIRO Robot")
    def initialize(self):
        self.cfg = load_config()
        logger.info(f"MIRO mode: {self.cfg.mode} | company code {self.cfg.company_code} | "
                    f"source status {self.cfg.source_status} | SAP backend {self.cfg.sap_backend}",
                    also_console=True)
        c = self.cfg
        logger.info(f"Tax code entry: {'ON (invoices.tax_code)' if c.enter_tax_code else 'OFF  <-- set MIRO_ENTER_TAX_CODE=true in .env'}"
                    f" | Calculate tax: {'ON' if c.calculate_tax else 'OFF'}"
                    f" | HSN check: {'ON' if c.check_hsn else 'OFF'}"
                    f" | step delay: {c.step_delay}s", also_console=True)
        if self.cfg.mode == "POST":
            logger.warn("MIRO_MODE=POST - invoices WILL be posted in SAP")

    @keyword("Connect To Invoice Database")
    def connect_db(self):
        self.db = MiroDb(self.cfg.pg_conninfo)
        self.db.connect()
        stale = self.db.release_stale()
        if stale:
            logger.warn(f"{stale} invoice(s) were IN_PROGRESS from a crashed run -> marked UNKNOWN "
                        f"(check them in SAP MIR4 before resetting miro_status)")

    @keyword("Get Invoices Ready For MIRO")
    def get_pending(self, invoice_id: int | None = None):
        rows = self.db.pending_invoices(self.cfg.source_status, self.cfg.mode,
                                        self.cfg.max_attempts, self.cfg.batch_limit,
                                        invoice_id=invoice_id)
        rows = [r for r in rows if self._key(r) not in self._done]
        logger.info(f"{len(rows)} invoice(s) with status {self.cfg.source_status} waiting for MIRO"
                    + (f" (invoice_id={invoice_id})" if invoice_id else ""),
                    also_console=True)
        return rows

    @staticmethod
    def _key(invoice) -> tuple:
        return int(invoice["id"]), str(invoice.get("updated_at") or "")

    @keyword("Wait For New Invoices")
    def wait_for_new(self) -> list:
        """SAP stays open and idle: look for new invoices for MIRO_IDLE_CLOSE_MINUTES. Empty list = time to close SAP."""
        minutes = self.cfg.idle_close_minutes
        if self.cfg.sap_backend != "gui" or minutes <= 0:
            return []
        if time.time() - self._started > 90 * 60:       # the dashboard stops a run after 120 minutes: end before that
            return []
        logger.console(f"No more invoices - waiting {minutes:g} minute(s) before closing SAP")
        deadline = time.time() + minutes * 60
        while time.time() < deadline:
            time.sleep(min(10.0, max(0.1, deadline - time.time())))
            rows = self.db.pending_invoices(self.cfg.source_status, self.cfg.mode,
                                            self.cfg.max_attempts, self.cfg.batch_limit)
            rows = [r for r in rows if self._key(r) not in self._done]
            if rows:
                logger.info(f"{len(rows)} new invoice(s) - SAP is still open", also_console=True)
                return rows
        return []

    @keyword("Shut Down SAP")
    def shut_down_sap(self):
        """Nothing came in for the idle time: close SAP completely (SAP left open overnight crashes the next day)."""
        if self.cfg.sap_backend != "gui" or self.cfg.idle_close_minutes <= 0:
            return
        wd = getattr(self, "_watchdog", None)
        if wd is not None:
            wd.stop()
        try:
            from miro.miro_screen import close_sap
            close_sap(self.sap)
        except Exception as exc:
            logger.warn(f"SAP close: {exc}")
        self.sap, self.miro = None, None
        if kill_sap():
            logger.info("SAP Logon / SAP GUI closed completely", also_console=True)
        else:
            logger.warn("SAP processes are still running after the close")

    @keyword("Has Pending Invoices")
    def has_pending(self) -> bool:
        """Quick check: are there any MATCHED invoices waiting? Used by the idle loop."""
        rows = self.db.pending_invoices(self.cfg.source_status, self.cfg.mode,
                                        self.cfg.max_attempts, 1)
        return len(rows) > 0

    @keyword("Close SAP Session")
    def close_sap_session(self):
        """Close SAP GUI gracefully. Used when no invoices are waiting or after a hang."""
        try:
            from miro.miro_screen import close_sap
            close_sap(self.sap)
        except Exception as exc:
            logger.warn(f"SAP close: {exc}")
        self.sap = None
        self.miro = None

    @keyword("Reopen SAP Session")
    @_track
    def reopen_sap_session(self):
        """Open a fresh SAP connection. Used by the idle loop after finding new invoices."""
        self.sap = connect_sap(self.cfg)
        self.sap.say = self._say
        self.miro = MiroScreen(self.sap, self.cfg)
        logger.info(f"SAP session reopened ({self.sap.screen_info()})", also_console=True)

    @keyword("Connect To SAP")
    @_track
    def connect_to_sap(self):
        try:
            self.sap = connect_sap(self.cfg)
        except SapLogonError:
            raise                                      # wrong password / locked user: never try twice
        except Exception as exc:
            if not (self.cfg.sap_hard_restart and self.cfg.sap_backend == "gui"):
                raise
            logger.warn(f"SAP did not open ({exc}) - closing SAP completely and opening it again")
            kill_sap()
            time.sleep(3)
            self.sap = connect_sap(self.cfg)
        self.sap.say = self._say
        self.miro = MiroScreen(self.sap, self.cfg)
        self._start_watchdog()
        logger.info(f"SAP session ready ({self.sap.screen_info()})", also_console=True)

    def _start_watchdog(self):
        """SAP Logon 'Not Responding' for sap_kill_seconds -> ended, so a robot call stuck in the frozen SAP fails at once."""
        if not getattr(self.cfg, "sap_hard_restart", False) or self.cfg.sap_backend != "gui":
            return
        wd = getattr(self, "_watchdog", None)
        if wd is not None and wd.is_alive():
            return
        def killed():
            self._sap_timeout = True
            logger.warn("SAP Logon was 'Not Responding' - SAP was ended by the watchdog; recovery follows")
        self._watchdog = SapWatchdog(limit=self.cfg.sap_kill_seconds, on_kill=killed)
        self._watchdog.start()

    # ================================================================ per invoice
    @keyword("Claim Invoice")
    def claim(self, invoice):
        self._error_kind = ""
        self._no_retry = False
        self._sap_timeout = False
        self._plan = None
        self._unplanned = 0.0
        self._sel_txt = ""
        if self.miro:
            self.miro.log = []
        self._done.add(self._key(invoice))
        ok = self.db.claim(int(invoice["id"]), self.cfg.mode, self.cfg.max_attempts)
        if not ok:
            self._run_stats["SKIPPED"] += 1
            logger.info(f"Invoice id={invoice['id']} already taken / finished - skipped")
        else:
            invoice["lines"] = self.db.invoice_lines(int(invoice["id"]))
            logger.info(f"=== Invoice {invoice['invoice_number']} | PO {invoice['po_number']} | "
                        f"GRN {invoice['grn_number']} | total {invoice['total']} ===", also_console=True)
        return ok

    @keyword("Open MIRO")
    @_track
    def open_miro(self):
        self.miro.open()

    @keyword("Enter Invoice Header")
    @_track
    def enter_header(self, invoice):
        self.miro.fill_header(invoice)

    @keyword("Enter Purchase Order")
    @_track
    def enter_po(self, invoice):
        self.miro.enter_po(invoice["po_number"])
        self._check_abap(invoice, "enter_po")
        self.miro.raise_if_already_entered("purchase order", wait=5.0)      # journal already in SAP -> stop, never touch the item table

    @keyword("Enter Tax And Business Place")
    @_track
    def enter_tax_and_plant(self, invoice):
        self.miro.fill_tax_and_plant(invoice)
        self._check_abap(invoice, "tax_and_plant")

    @keyword("Fix Withholding Tax")
    @_track
    def fix_withholding_tax(self, invoice):
        """Withholding tax tab: keep only the TDS line (194Q or 194C) of the invoice's PO document type
        and clear every other WTax code."""
        start = len(self.miro.log)
        try:
            keep = wht_type(invoice, self.cfg.doc_type_file)      # 194Q / 194C of the PO document type (business Excel)
            self.miro.note(f"Withholding tax {keep} (PO document type {invoice.get('po_doc_type')})")
            self.miro.handle_withholding_tax(keep)
            self._check_abap(invoice, "withholding_tax")
        finally:                                        # show what the step saw / did, also when it failed
            for line in self.miro.log[start:]:
                logger.info(line, also_console=True)

    @keyword("Select GRN Lines")
    @_track
    def select_grn_lines(self, invoice):
        """Reads the MIRO item table, keeps only rows whose Reference Document = GRN number,
        checks them against the invoice from the DB, then ticks exactly those rows."""
        dup = self.miro.already_entered_message()
        if dup:                                                 # journal already in SAP -> no line items are read
            raise MiroDataError(f"SAP duplicate-invoice: {dup}")
        # service invoice: the Service Entry Sheet identifies the line (the GRN number is read too, only as a fallback hint in the log)
        ref = str(invoice.get("service_entry_sheet") or "") if is_service(invoice) else str(invoice.get("grn_number") or "")
        want_blank = bool(extra_charges(invoice)) and not is_service(invoice)   # freight / packing / insurance rows carry no GRN
        rows = self.miro.read_rows(grn=ref, with_blank_ref=want_blank)          # fast: heavy columns only for the GRN rows (+ blank-ref rows when charges exist)
        # GRN value may differ from the invoice taxable value by freight etc. that is later
        # booked as unplanned delivery costs -> allow that much difference here
        plan = plan_selection(rows, invoice, self.cfg.amount_tolerance + self.cfg.max_unplanned_cost)
        for w in plan.warnings:
            logger.warn(f"{invoice['invoice_number']}: {w}")
            self.miro.note(w)
        self.miro.select_rows(plan.indexes)
        self._sel_txt = ",".join(str(i + 1) for i in plan.indexes)   # original row numbers
        if self.cfg.refresh_items:
            old_rows = [r.index + 1 for r in plan.all_rows]
            new_rows = self.miro.refresh_items(plan.all_rows)       # new row numbers after Refresh (GRN rows + charge rows)
            order = {r.index: i for i, r in enumerate(plan.all_rows)}      # Refresh keeps the order of the rows
            ncharge = {r.index for r in plan.charge_rows}
            plan.rows = [n for o, n in zip(plan.all_rows, new_rows) if o.index not in ncharge]
            plan.charge_rows = [n for o, n in zip(plan.all_rows, new_rows) if o.index in ncharge]
            logger.info(f"Refresh: rows {old_rows} kept, other rows removed -> now rows "
                        f"{[r.index + 1 for r in new_rows]}", also_console=True)
        self._plan = plan
        msg = (f"Selected {len(plan.rows)} row(s) {[r.index + 1 for r in plan.rows]} for "
               f"{'Service Entry Sheet ' + str(invoice.get('service_entry_sheet')) if is_service(invoice) else 'GRN ' + str(invoice['grn_number'])} = {plan.selected_amount:,.2f} "
               f"(invoice taxable {float(invoice.get('subtotal') or 0):,.2f})")
        if plan.charge_rows:
            msg += f"; charge rows (no GRN) {[r.index + 1 for r in plan.charge_rows]} = {sum(r.amount for r in plan.charge_rows):,.2f}"
        if plan.other_grns:
            msg += f"; other GRNs left unselected: {plan.other_grns}"
        self.miro.note(msg)
        logger.info(msg, also_console=True)

    @keyword("Check And Fix HSN")
    @_track
    def check_hsn(self, invoice):
        """HSN/SAC column of the selected GRN rows must equal the HSN in the database;
        different -> the cell is overwritten with the DB value."""
        sub = is_subcontract(invoice)
        if (not self.cfg.check_hsn and not sub) or not self._plan:
            return
        rows = {r.index: r for r in self.miro.read_rows(only={r.index for r in self._plan.rows})}
        selected = [rows[r.index] for r in self._plan.rows if r.index in rows]
        if sub:                                                    # PO series 83: every row must carry the default HSN
            hsn = self.cfg.subcontract_default_hsn
            self.miro.note(f"Subcontract invoice (PO {invoice.get('po_number')}): HSN must be {hsn}")
            logger.info(f"Subcontract invoice: HSN must be {hsn} (invoice HSN ignored)", also_console=True)
            changes, notes = plan_hsn(selected, with_default_hsn(invoice, hsn), self.cfg.amount_tolerance)
        else:
            changes, notes = plan_hsn(selected, invoice, self.cfg.amount_tolerance)
        for n in notes:
            self.miro.note(n)
            logger.info(n, also_console=True)
        self.miro.update_hsn(changes)
        if changes:
            logger.info(f"HSN corrected on {len(changes)} row(s)", also_console=True)

    @keyword("Enter Amount And Settle Balance")
    @_track
    def amount_and_balance(self, invoice):
        """Amount = invoice total. Balance 0 -> OK, the Details tab is NOT opened. Balance > 0 (up to
        MIRO_MAX_UNPLANNED_COST) -> Details tab: Doc. Type by plant + Unpl. Del. Csts = balance. Balance must end at 0."""
        bal = self.miro.enter_amount(invoice)
        self._check_abap(invoice, "enter_amount")
        logger.info(f"Balance after amount: {bal:,.2f}", also_console=True)
        unpl = self.miro.settle_balance(invoice, bal)
        self._unplanned = unpl
        if unpl:
            logger.info(f"Doc. Type set: {invoice.get('doc_type') or '-'} {invoice.get('doc_type_desc') or ''}".strip(),
                        also_console=True)
            logger.info(f"Unpl. Del. Csts {unpl:,.2f} entered - balance 0", also_console=True)
        else:
            logger.info("Balance OK (0.00)", also_console=True)
            # balance 0: nothing else on the Details tab, but the Doc. Type of the invoice's plant is always set
            key = self.miro.fill_details(invoice)
            logger.info(f"Doc. Type set on Details tab: {key} (plant doc type of the invoice: "
                        f"{invoice.get('doc_type') or '-'} {invoice.get('doc_type_desc') or ''})".strip()
                        if key else
                        "Doc. Type: invoice has no doc_type - SAP default kept (SAP will be asked at Save)",
                        also_console=True)

    @keyword("Simulate Invoice")
    @_track
    def simulate(self, invoice):
        if not self.cfg.simulate:
            return
        info = self.miro.simulate()
        self._check_abap(invoice, "simulate")
        self._screenshot(invoice, "simulated")
        logger.info(f"Simulate OK {('- ' + info) if info else ''}", also_console=True)

    @keyword("Complete Invoice")
    @_track
    def complete(self, invoice):
        """CHECK -> leave without saving | PARK -> park | POST -> post. Records the result."""
        inv_id = int(invoice["id"])
        shot = self._screenshot(invoice, "before_save")
        sel = getattr(self, "_sel_txt", "")
        detail = {"mode": self.cfg.mode, "screenshot": shot, "sap_log": self.miro.log,
                  "selected_amount": self._plan.selected_amount if self._plan else None,
                  "unplanned_delivery_costs": getattr(self, "_unplanned", 0.0)}

        if self.cfg.mode == "CHECK":
            self.miro.leave()
            self._finish(inv_id, "CHECKED", "Filled and verified in MIRO - not saved (CHECK mode)",
                         "", sel, detail)
            return "CHECKED"

        self._error_kind = "SAVE"                      # from here an exception may mean "saved?"
        try:
            with self.sap.long_wait(self.cfg.save_wait_timeout):
                doc, txt = self.miro.park() if self.cfg.mode == "PARK" else self.miro.post()
        except SapTimeoutError:
            self._error_kind = "SAVE"                  # SAP went silent while saving: the document MAY exist -> UNKNOWN, no retry
            raise
        except (SapError, MiroDataError):
            self._error_kind = "SAP"                   # SAP explicitly refused -> nothing saved
            self._no_retry = True                      # a failure while posting / parking is never retried
            raise
        status = "PARKED" if self.cfg.mode == "PARK" else "POSTED"
        if not doc:
            self._error_kind = "SAVE"
            raise SapError(f"No document number after {self.cfg.mode}: '{txt}'")
        self._error_kind = ""
        self._finish(inv_id, status, txt, doc, sel, detail, journal=extract_journal_number(txt))
        logger.info(f"{status}: SAP document {doc}" + (f" | Journal Entry {extract_journal_number(txt)}" if extract_journal_number(txt) else ""), also_console=True)

        # POSTED → move PDF from processing/ to output/ with rename <GRN>_<Journal>_invoice.pdf
        if status == "POSTED":
            try:
                self._move_to_output(invoice, doc)
            except Exception as exc:
                logger.warn(f"Could not move PDF to output folder: {exc}")

        return status

    def _move_to_output(self, invoice, doc_number: str) -> None:
        """The PDF follows the result in the DB: the dashboard moves it to output/ (renamed) right after the run
        and every few seconds while it runs - the robot itself does not touch the folders."""
        logger.debug(f"{invoice.get('invoice_number')}: PDF is moved to output/ by the dashboard")

    @keyword("Should Retry Invoice")
    def should_retry(self, invoice, error):
        """True when the invoice failed the FIRST time with a SAP / technical error and may be tried once more now.
        Never for a data problem (a second try gives the same answer) and never for an error while saving
        (the document may already exist in SAP - a second try could post it twice)."""
        kind = self._error_kind or "TECH"
        ok = (self.cfg.retry_on_failure > 0 and kind in ("SAP", "TECH")      # retry only when MIRO_RETRY_ON_FAILURE>0 in .env
              and not getattr(self, "_no_retry", False))                     # ... and never after a failed post / park
        if ok and (self._sap_timeout or self.sap is None or not self.sap.is_responding()):
            # SAP did not answer: close it, open a fresh session, make sure it works - and only retry when the
            # invoice is still ours and nothing was saved (never blindly repeat a posting).
            recovered = self.recover_sap(f"timeout on invoice {invoice.get('invoice_number')}: {error}")
            now = self.db.current_status(int(invoice["id"]))
            if now != "IN_PROGRESS":
                logger.warn(f"{invoice.get('invoice_number')}: MIRO status is '{now}' after the SAP timeout - not retrying")
                ok = False
            elif not recovered:
                ok = False
        logger.info(f"{invoice.get('invoice_number')}: first try failed ({kind}: {error}) -> "
                    f"{'retrying once' if ok else 'no retry for this kind of error'}", also_console=True)
        return ok

    @keyword("Prepare Retry")
    def prepare_retry(self, invoice):
        """Back to a clean MIRO screen and a clean per-invoice state before the second try."""
        self._screenshot(invoice, "first_try_error")
        self._error_kind = ""
        self._plan = None
        self._unplanned = 0.0
        self._sel_txt = ""
        if self.miro:
            try:
                self.miro.leave()
            except Exception as exc:                    # the screen may be in a bad state; Open MIRO will try again
                logger.warn(f"Reset before retry failed: {exc}")
            self.miro.log = []
        logger.info(f"=== RETRY 1/1: invoice {invoice.get('invoice_number')} ===", also_console=True)

    @keyword("Record Failure")
    def record_failure(self, invoice, error, retried=False):
        """Classifies the error and stores it:
             data problem           -> REVIEW  (not retried)
             error while saving     -> UNKNOWN (check in SAP, not retried)
             other SAP / tech error -> FAILED  (retried next run)
        SAP / TECH errors also trigger a move to exception/sap_error/ in the invoice folder."""
        kind = self._error_kind or "TECH"
        status = {"DATA": "REVIEW", "SAVE": "UNKNOWN"}.get(kind, "FAILED")
        shot = self._screenshot(invoice, "error")
        detail = {"mode": self.cfg.mode, "error_kind": kind, "screenshot": shot,
                  "sap_log": self.miro.log if self.miro else []}
        try:
            self.db.rollback()
            raw = str(error)
            if raw.lower().startswith("keyword timeout") or "did not answer in time" in raw.lower():
                try:                                        # the step hung - was it on a screen that says 'already entered'?
                    dup = self.miro.already_entered_message() if self.miro else ""
                except Exception:
                    dup = ""
                if dup:
                    raw, kind, status = f"SAP duplicate-invoice: {dup}", "DATA", "REVIEW"
            if raw.lower().startswith("keyword timeout"):      # Robot Framework's own step timeout -> say it clearly on the dashboard
                raw = (f"SAP timeout: a SAP step did not answer in time - posting stopped ({raw.rstrip('.')})")
            msg = raw + (" [failed again after 1 retry]" if str(retried).lower() in ("true", "1", "yes") else "")
            dup_journal = extract_journal_number(msg) if is_duplicate_message(msg) else ""
            if dup_journal:                                 # invoice already in SAP: keep that journal entry number
                detail["existing_journal"] = dup_journal
            self._finish(int(invoice["id"]), status, msg, "", "", detail, journal=dup_journal)
        except Exception as e:                          # DB down: never hide the SAP error
            logger.error(f"Could not write failure to DB: {e}")
        logger.warn(f"{invoice.get('invoice_number')}: {status} - {error}")

        # SAP / robot errors -> move PDF to exception/sap_error/ folder
        if kind in ("SAP", "TECH", "SAVE"):
            try:
                self._move_to_sap_error(invoice, reason=kind.lower())
            except Exception as exc:
                logger.warn(f"Could not move PDF to sap_error folder: {exc}")

        if self.miro and status != "UNKNOWN":
            try:
                self.miro.leave()
            except Exception as exc:                    # a dead SAP session must not stop the run - recovery follows
                logger.warn(f"Could not leave the MIRO screen after the failure: {exc}")
        return status

    def _move_to_sap_error(self, invoice, reason: str = "sap_error") -> None:
        """The dashboard moves the PDF to exception/sap_error/ when it sees the FAILED / REVIEW / UNKNOWN result in the DB."""
        logger.debug(f"{invoice.get('invoice_number')}: PDF is moved to exception/sap_error by the dashboard")

    # ================================================================ SAP recovery
    def recover_sap(self, reason: str = "") -> bool:
        """Close the SAP session the robot opened, open a fresh one, re-create the scripting objects and check that
        SAP answers (within the response timeout). Two attempts. Returns True when SAP works again."""
        started = datetime.now()
        logger.warn(f"SAP RECOVERY started ({reason or 'no reason given'})")
        n = dismiss_crash_dialogs()
        if n:
            logger.warn(f"SAP GUI crash dialog closed ({n}) - SAP GUI had crashed")
        try:
            from miro.miro_screen import close_sap
            close_sap(self.sap)
        except Exception as exc:
            logger.warn(f"SAP recovery: close failed ({exc}) - continuing with a new session")
        self.sap, self.miro, self._sap_timeout = None, None, False
        time.sleep(3)                                      # let SAP finish closing the window before looking for / opening one
        hard = getattr(self.cfg, "sap_hard_restart", False) and self.cfg.sap_backend == "gui"
        for attempt in (1, 2, 3):
            if hard:                                       # SAP did not answer: always close it completely, then start it again
                # closing one connection through a frozen SAP Logon does nothing - close SAP completely (as a person
                # does by hand) and let get_scripting_application() start it again
                logger.warn("SAP RECOVERY: ending SAP Logon / SAP GUI completely and starting SAP again")
                ok = kill_sap()
                if not ok:
                    logger.warn("some SAP processes are still running after the kill")
                time.sleep(5)                              # let Windows release SAP before it is started again
            try:
                self.sap = connect_sap(self.cfg)
                self.sap.say = self._say
                self.miro = MiroScreen(self.sap, self.cfg)
                self._start_watchdog()
                if self.sap.is_responding():
                    secs = (datetime.now() - started).total_seconds()
                    logger.info(f"SAP RECOVERY ok on attempt {attempt} after {secs:.0f}s ({self.sap.screen_info()})",
                                also_console=True)
                    self._run_stats["SAP_RECOVERED"] = self._run_stats.get("SAP_RECOVERED", 0) + 1
                    return True
                logger.warn(f"SAP recovery attempt {attempt}: new session does not respond")
            except Exception as exc:
                logger.warn(f"SAP recovery attempt {attempt} failed: {exc}")
            self.sap, self.miro = None, None
            time.sleep(2)
        logger.error("SAP RECOVERY FAILED - SAP could not be reopened")
        logger.console("SAP RECOVERY FAILED - SAP could not be reopened")
        return False

    @keyword("Ensure SAP Responding")
    def ensure_sap_responding(self, error=""):
        """After a failed invoice: if SAP timed out / is gone / does not answer, recover it. Returns True when SAP is
        usable, False when it cannot be recovered (the run must stop; the failed invoice is already FAILED ->
        exception/sap_error and the waiting invoices stay untouched)."""
        text = str(error).lower()
        if dismiss_crash_dialogs():
            self._sap_timeout = True                       # a crash dialog = the session is dead even if no timeout was seen
        hung = self._sap_timeout or self.sap is None or any(k in text for k in ("timeout", "not responding", "hang"))
        if not hung and self.sap is not None and self.sap.is_responding():
            return True
        return self.recover_sap(f"after error: {error}")

    @keyword("Reset SAP Screen")
    def reset_screen(self):
        if self.miro:
            self.miro.leave()

    # ================================================================ teardown
    @keyword("Write Run Summary")
    def summary(self):
        s = self._run_stats
        line = " | ".join(f"{k} {v}" for k, v in s.items())
        logger.info(f"MIRO run finished: {line}", also_console=True)
        out = self.cfg.output_dir / f"run_summary_{datetime.now():%Y%m%d_%H%M%S}.json"
        out.write_text(json.dumps(s, indent=2), encoding="utf-8")
        return s

    @keyword("Close Connections")
    def close(self):
        wd = getattr(self, "_watchdog", None)
        if wd is not None:
            wd.stop()
        try:
            from miro.miro_screen import close_sap
            close_sap(self.sap)                   # closes the SAP window only if the robot opened it
        except Exception as exc:
            logger.warn(f"SAP close skipped: {exc}")
        if self.db:
            self.db.close()

    # ================================================================ helpers
    def _say(self, msg):
        """Every SAP step: always in log.html; on the console too in watch mode."""
        logger.info(msg)
        if self.cfg.step_delay > 0:
            logger.console(msg)

    def _finish(self, inv_id, status, message, doc, sel, detail, journal=""):
        prefix = "[CHECK] " if self.cfg.mode == "CHECK" else ""
        self.db.finish(inv_id, status, prefix + message, doc, sel, detail,
                       write_invoice=self.cfg.mode != "CHECK", journal_number=journal)
        self._run_stats[status] = self._run_stats.get(status, 0) + 1

    def _screenshot(self, invoice, tag):
        if not self.sap:
            return ""
        safe = "".join(ch if ch.isalnum() else "_" for ch in str(invoice.get("invoice_number", "")))
        path = self.cfg.output_dir / "screenshots" / f"{invoice['id']}_{safe}_{tag}_{datetime.now():%H%M%S}.png"
        p = self.sap.screenshot(path)
        if p:
            logger.info(f"Screenshot: {p}")
        return p

    def _check_abap(self, invoice, stage: str) -> None:
        """Check if SAP showed an ABAP error or unexpected screen after any step.
        Raises SapError with the error text (txn, screen, title, status) — no screenshot."""
        if not self.miro:
            return
        self.miro.check_for_abap_error(stage, screenshot_path=None)
