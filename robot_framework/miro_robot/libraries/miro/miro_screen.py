"""
SAP logon + MIRO screen operations, based on the field IDs in the SAP GUI recording:

  login        wnd[0]/usr/txtRSYST-BNAME, pwdRSYST-BCODE
  company code wnd[1]/usr/ctxtBKPF-BUKRS
  header       ...SAPLFDCB:0010/ctxtINVFO-BLDAT (invoice date), txtINVFO-XBLNR (reference)
  PO           ...SAPLMR1M:6211/ctxtRM08M-EBELN
  item table   ...SAPLMR1M:6310/tblSAPLMR1MTC_MR1M  (+ btnDESELECT_ALL, getAbsoluteRow(n).selected)
  collapse     wnd[0]/usr/btnRM08M-HEADER_COLLAPSE

All fields are located by technical NAME (FindByName), so the code keeps working when the
subscreen number changes (6005 expanded / 6006 collapsed header).
"""
from __future__ import annotations
import logging
import re
import time

from .config import Config
from .matching import (MiroDataError, charge_parts, extra_charges, MiroRow, extract_document_number, extract_journal_number, is_timeout_message, wrong_doc_type, format_sap_amount,
                       format_sap_date, is_duplicate_message, parse_sap_number)
from .sapgui import SapError, SapLogonError, SapSession, SapTimeoutError, dismiss_crash_dialogs, get_scripting_application

log = logging.getLogger("miro.screen")

TABLE = "SAPLMR1MTC_MR1M"


# ======================================================================= LOGON

def _logged_on(sess) -> bool:
    try:
        return bool(sess.Info.User) and sess.Info.Program != "SAPMSYST"
    except Exception:
        return False


class _Retry(Exception):
    pass


def connect_sap(cfg: Config) -> SapSession:
    if dismiss_crash_dialogs():                     # a "Sapfewdbg Exception" window of an earlier SAP GUI crash blocks everything
        log.warning("closed a SAP GUI crash dialog before connecting")
        time.sleep(2)
    app = get_scripting_application(cfg)

    # 1) reuse an already logged-on session of the right client (never open another window if one exists)
    seen: list[str] = []
    try:
        for ci in range(app.Children.Count):
            conn = app.Children.ElementAt(ci)
            for si in range(conn.Children.Count):
                sess = conn.Children.ElementAt(si)
                try:
                    info = (f"{getattr(conn, 'Description', '?')}/session{si}: user={sess.Info.User or '-'} "
                            f"client={sess.Info.Client or '-'} program={sess.Info.Program}")
                except Exception as exc:
                    seen.append(f"connection {ci} session {si}: unreadable ({exc})")
                    continue
                if not _logged_on(sess):
                    seen.append(info + " -> skipped (not logged on)")
                    continue
                if cfg.sap_client and str(sess.Info.Client) != str(cfg.sap_client):
                    seen.append(info + f" -> skipped (client != {cfg.sap_client})")
                    continue
                if cfg.sap_user and str(sess.Info.User).upper() != cfg.sap_user.upper():
                    seen.append(info + f" -> skipped (user != {cfg.sap_user})")
                    continue
                log.info("reusing open SAP session %s", info)
                s = SapSession(sess, cfg)
                s.opened_by_robot = False
                try:
                    s.find("wnd[0]").Maximize()          # cosmetic - must NEVER decide whether we reuse
                except Exception as exc:
                    log.warning("could not maximize the reused SAP window (%s) - continuing", exc)
                return s
    except Exception as exc:
        log.warning("SAP session scan failed (%s)", exc)
    if seen:
        log.warning("no reusable SAP session; found: %s", " | ".join(seen))

    # 2) an already open connection of this system that is still on the logon screen -> log on there
    if cfg.sap_connection:
        try:
            for ci in range(app.Children.Count):
                conn = app.Children.ElementAt(ci)
                if str(getattr(conn, "Description", "")).strip().lower() != cfg.sap_connection.strip().lower():
                    continue
                for si in range(conn.Children.Count):
                    sess = conn.Children.ElementAt(si)
                    if not _logged_on(sess):
                        s = SapSession(sess, cfg)
                        s.opened_by_robot = False
                        try:
                            s.find("wnd[0]").Maximize()
                            logon(s, cfg)
                            return s
                        except SapLogonError:
                            raise                         # wrong / expired password: stop, do not try again
                        except Exception as exc:
                            # a half-closed / stuck logon window (typical right after a SAP recovery): it is useless,
                            # close it and open a clean connection instead of failing the whole run
                            log.warning("open logon window of %s could not be used (%s) - closing it", cfg.sap_connection, exc)
                            try:
                                conn.CloseConnection()
                                time.sleep(3)
                            except Exception as exc2:
                                log.warning("could not close the stuck logon window: %s", exc2)
                            raise _Retry()
        except _Retry:
            pass                                          # fall through to step 3 (new connection)
        except SapError:
            raise
        except Exception as exc:
            log.warning("could not reuse the open logon screen (%s) - opening a new connection", exc)

    # 3) last resort: open the connection from SAP Logon pad and log on (closed again by close_sap)
    if not cfg.sap_connection:
        raise SapError("No logged-on SAP session found and SAP_CONNECTION is not set "
                       "(name of the system in SAP Logon, e.g. 'KTFL PRD')")
    conn, last = None, None
    for _try in range(4):                                # SAP Logon that has just been started may not be ready yet
        try:
            conn = app.OpenConnection(cfg.sap_connection, True)
            break
        except Exception as exc:
            last = exc
            log.warning("OpenConnection(%s) failed (%s) - waiting, then trying again", cfg.sap_connection, exc)
            time.sleep(5)
    if conn is None:
        raise SapError(f"Could not open the SAP connection '{cfg.sap_connection}': {last}")
    sess = None                                          # the session object appears a moment AFTER OpenConnection returns: wait for it
    seen_conns: list[str] = []
    for _w in range(40):
        try:                                             # a) the connection object OpenConnection returned
            if int(conn.Children.Count) > 0:
                sess = conn.Children.ElementAt(0)
                break
        except Exception as exc:
            last = exc
        try:                                             # b) the same system among ALL open connections (the returned object can be a stale handle)
            seen_conns = []
            for ci in range(int(app.Children.Count) - 1, -1, -1):
                c2 = app.Children.ElementAt(ci)
                seen_conns.append(str(getattr(c2, "Description", "?")))
                if str(getattr(c2, "Description", "")).strip().lower() == cfg.sap_connection.strip().lower() and int(c2.Children.Count) > 0:
                    conn, sess = c2, c2.Children.ElementAt(0)
                    break
            if sess is not None:
                break
        except Exception as exc:
            last = exc
        try:                                             # c) the window SAP GUI itself says is active
            act = app.ActiveSession
            if act is not None and not _logged_on(act):
                sess, conn = act, act.Parent
                break
        except Exception as exc:
            last = exc
        time.sleep(0.5)
    if sess is None:
        try:
            conn.CloseConnection()
        except Exception:
            pass
        raise SapError(f"SAP connection '{cfg.sap_connection}' opened but shows no session after 20 s "
                       f"(connections seen by scripting: {seen_conns or 'none'}; check the system name in SAP Logon / SAP_CONNECTION, "
                       f"that scripting is enabled on the SERVER too - profile parameter sapgui/user_scripting = TRUE): {last}")
    s = SapSession(sess, cfg)
    s.opened_by_robot = True                             # closed again by close_sap (never the user's own windows)
    s.connection = conn
    try:
        s.find("wnd[0]").Maximize()
        logon(s, cfg)
    except Exception:
        close_sap(s)                                     # do not leave a dead logon window behind
        raise
    return s


def close_sap(s) -> None:
    """Close the SAP window ONLY if the robot opened it (the user's own sessions are never touched)."""
    if s is None or not getattr(s, "opened_by_robot", False):
        return
    try:
        s.connection.CloseConnection()
    except Exception as exc:
        log.warning("could not close the SAP connection the robot opened: %s", exc)


def _wait_logon_screen(s: SapSession, seconds: float = 12.0) -> str:
    """'fields' = user/password screen, 'popup' = a dialog is open (e.g. multiple-logon), '' = neither appeared in time."""
    deadline = time.time() + seconds
    while True:
        if s.exists("wnd[0]/usr/txtRSYST-BNAME"):
            return "fields"
        if s.popup_open():
            return "popup"
        if time.time() >= deadline:
            return ""
        time.sleep(0.5)


def logon(s: SapSession, cfg: Config) -> None:
    if _logged_on(s.s):
        return
    if not (cfg.sap_user and cfg.sap_password):
        raise SapLogonError("SAP_USER / SAP_PASSWORD environment variables are not set")
    state = _wait_logon_screen(s)
    if state == "":
        raise SapError("SAP logon screen is not available (no user field and no dialog) - "
                       f"screen {s.screen_info()}")
    if state == "fields":
        if s.exists("wnd[0]/usr/txtRSYST-MANDT") and cfg.sap_client:
            s.find("wnd[0]/usr/txtRSYST-MANDT").Text = cfg.sap_client
        s.find("wnd[0]/usr/txtRSYST-BNAME").Text = cfg.sap_user
        s.find("wnd[0]/usr/pwdRSYST-BCODE").Text = cfg.sap_password
        if s.exists("wnd[0]/usr/txtRSYST-LANGU") and cfg.sap_language:
            s.find("wnd[0]/usr/txtRSYST-LANGU").Text = cfg.sap_language
        s.enter()
    else:
        log.warning("SAP is already past the password field (dialog open) - continuing with the dialog")

    for _ in range(6):                                   # popups after logon
        mt, txt = s.status()
        if mt in ("E", "A") and not _logged_on(s.s):
            raise SapLogonError(f"SAP logon failed: {txt}")
        if not s.popup_open():
            break
        if s.exists("wnd[1]/usr/pwdRSYST-NCODE"):
            raise SapLogonError("SAP asks for a NEW password for the robot user - change it manually")
        opt = f"wnd[1]/usr/radMULTI_LOGON_OPT{cfg.sap_multi_logon_option}"
        if s.exists(opt):                                # "user already logged on" popup
            s.find(opt).Select()
        if s.exists("wnd[1]/tbar[0]/btn[0]"):
            s.find("wnd[1]/tbar[0]/btn[0]").Press()
            s.wait_ready()
        else:
            s.enter(1)

    if not _logged_on(s.s):
        _, txt = s.status()
        raise SapError(f"SAP logon not completed ({txt or 'still on logon screen'})")


# ======================================================================= DB fields

def tax_code(inv: dict) -> str:
    """invoices.tax_code (e.g. I3); older rows: gst_tax_code / sap_tax_code."""
    for k in ("tax_code", "gst_tax_code", "sap_tax_code"):
        v = str(inv.get(k) or "").strip().upper()
        if v:
            return v
    return ""


def _norm(t: str) -> str:
    return " ".join(str(t or "").lower().replace("'", "'").split())


def pick_doc_type(entries: list[tuple[str, str]], key: str = "", desc: str = "") -> str:
    """The drop-down entry for an invoice: exact description, then exact key, then a unique description that
    contains / is contained in the wanted text. Returns the SAP key ('' = not found / not unique)."""
    d, k = _norm(desc), str(key or "").strip().upper()
    if d:
        hit = [ek for ek, ev in entries if _norm(ev) == d]
        if len(hit) == 1:
            return hit[0]
    if k:
        hit = [ek for ek, _ in entries if ek.strip().upper() == k]
        if len(hit) == 1:
            return hit[0]
    if d:
        hit = [ek for ek, ev in entries if d in _norm(ev) or (_norm(ev) and _norm(ev) in d)]
        if len(hit) == 1:
            return hit[0]
    return ""


def business_place(inv: dict) -> str:
    """invoices.business_place (e.g. 2002); fallback plant_code."""
    for k in ("business_place", "plant_code"):
        v = str(inv.get(k) or "").strip()
        if v:
            return v
    return ""


# ======================================================================= MIRO

class MiroScreen:
    def __init__(self, s: SapSession, cfg: Config):
        self.s = s
        self.cfg = cfg
        self.log: list[str] = []
        self.collapsed = False

    def note(self, msg: str) -> None:
        self.log.append(msg)

    # ------------------------------------------------------------ messages
    def handle_messages(self, stage: str, max_confirms: int = 4) -> None:
        """After an Enter: raise on errors, stop on duplicate-invoice warning,
        confirm other warnings / info popups with Enter."""
        for _ in range(max_confirms):
            if self.s.popup_open():
                ptxt = self.s.popup_text()
                if self.s.exists("wnd[1]/usr/ctxtBKPF-BUKRS"):
                    return                                     # company-code popup handled elsewhere
                self.note(f"[{stage}] popup: {ptxt}")
                if is_timeout_message(ptxt):
                    raise SapTimeoutError(f"SAP timeout message at '{stage}': {ptxt}")
                if self.cfg.stop_on_duplicate_warning and is_duplicate_message(ptxt):
                    raise MiroDataError(f"SAP duplicate-invoice: {ptxt}")
                self.s.enter(1)
                continue
            mt, txt = self.s.status()
            if is_timeout_message(txt):                        # stop at once - no further line-item work
                raise SapTimeoutError(f"SAP timeout message at '{stage}': {txt}")
            if mt in ("E", "A"):
                if is_duplicate_message(txt):
                    # "Check if invoice already entered under journal entry 2729005026 2027": the invoice IS in SAP.
                    # Not a SAP malfunction -> no retry; the dashboard names the PDF after that journal entry.
                    raise MiroDataError(f"SAP duplicate-invoice: {txt}")
                raise SapError(f"[{stage}] SAP error: {txt}")
            if mt == "W":
                self.note(f"[{stage}] warning: {txt}")
                if self.cfg.stop_on_duplicate_warning and is_duplicate_message(txt):
                    raise MiroDataError(f"SAP duplicate-invoice: {txt}")
                self.s.enter()                                  # confirm warning
                continue
            if txt:
                self.note(f"[{stage}] {mt or 'msg'}: {txt}")
            return

    # ------------------------------------------------------------ ABAP / wrong-page detection
    def check_for_abap_error(self, stage: str, screenshot_path=None) -> None:
        """Detect SAP ABAP runtime error page or any unexpected screen (not MIRO/MRM).
        Takes a screenshot of the error page, then raises SapError with the screen details.
        Call this whenever SAP might have jumped to a different screen unexpectedly."""
        try:
            info = self.s.screen_info()
            txn = self.s.transaction().upper()
            title = str(self.s.find("wnd[0]").Text or "")
        except Exception:
            return   # can't even read the screen - let the caller handle it

        # ABAP runtime error pages: transaction SM13, ABAP dump viewer, or title contains "Runtime Error"
        is_abap = (
            "SM13" in info or
            "SAPMSSY0" in info or
            txn in ("SM13", "ABAP") or
            "runtime error" in title.lower() or
            "abap" in title.lower() or
            "dump" in title.lower()
        )

        # Wrong page: not MIRO and not a known MRM sub-screen
        is_wrong_page = (
            txn not in ("MIRO", "SM30", "") and
            "MRM" not in info and
            not self.s.popup_open()
        )

        if is_abap or is_wrong_page:
            # Take screenshot of the error page
            if screenshot_path:
                try:
                    self.s.screenshot(screenshot_path)
                    log.warning("SAP error page screenshot saved: %s", screenshot_path)
                except Exception:
                    pass
            _, stxt = self.s.status()
            page_desc = f"txn={txn} screen={info} title='{title}'"
            if is_abap:
                raise SapError(f"[{stage}] ABAP runtime error on SAP screen: {page_desc} | status: {stxt}")
            else:
                raise SapError(f"[{stage}] SAP showed unexpected screen (expected MIRO): {page_desc} | status: {stxt}")

    # ------------------------------------------------------------ start
    def open(self) -> None:
        self.leave()                                          # clean start, discards any half-entered doc
        self.collapsed = False
        self.s.okcode("/nMIRO")
        # Dismiss any popups that appear after /nMIRO (e.g. session warnings, info dialogs)
        for _ in range(5):
            if not self.s.popup_open():
                break
            ptxt = self.s.popup_text()
            if self.s.exists("wnd[1]/usr/ctxtBKPF-BUKRS"):
                # Company-code popup — fill it and confirm
                self.s.find("wnd[1]/usr/ctxtBKPF-BUKRS").Text = self.cfg.company_code
                self.s.enter(1)
                break
            self.note(f"[open MIRO] popup dismissed: {ptxt[:120]}")
            self.s.enter(1)
        # Legacy path: company-code popup after /nMIRO (no loop caught it yet)
        if self.s.exists("wnd[1]/usr/ctxtBKPF-BUKRS"):
            self.s.find("wnd[1]/usr/ctxtBKPF-BUKRS").Text = self.cfg.company_code
            self.s.enter(1)
        if self.s.transaction().upper() != "MIRO":
            _, txt = self.s.status()
            raise SapError(f"Could not open MIRO ({txt or self.s.screen_info()})")

        title = str(self.s.find("wnd[0]").Text or "")
        if self.cfg.company_code and self.cfg.company_code not in title:
            self.note(f"MIRO opened for '{title}' - switching to company code {self.cfg.company_code}")
            self.s.select_menu("Edit", "Switch Company Code")
            self.s.find("wnd[1]/usr/ctxtBKPF-BUKRS").Text = self.cfg.company_code
            self.s.enter(1)
            title = str(self.s.find("wnd[0]").Text or "")
            if self.cfg.company_code not in title:
                raise SapError(f"MIRO is not in company code {self.cfg.company_code}: '{title}'")

    # ------------------------------------------------------------ header (Basic data tab)
    def select_tab(self, tab: str) -> None:
        """HEADER_TOTAL = Basic data, HEADER_FI = Details."""
        self.expand_header()
        el = self.s.find_name(tab, types=("GuiTab",), required=False)
        if el is None:
            raise SapError(f"MIRO header tab {tab} not found ({self.s.screen_info()})")
        self.s._show(el, f"Open tab {'Details' if tab == 'HEADER_FI' else 'Basic data'}")
        el.Select()
        self.s.wait_ready()

    def expand_header(self) -> None:
        if self.collapsed:
            self.s.press_name("RM08M-HEADER_COLLAPSE")
            self.collapsed = False

    def fill_header(self, inv: dict) -> None:
        """Basic data part 1 (before the PO): date, reference, currency -> Enter."""
        c = self.cfg
        date = format_sap_date(inv.get("invoice_date"), c.sap_date_format)
        ref = str(inv.get("invoice_number") or "").strip()
        if not ref:
            raise MiroDataError("Invoice number is empty")
        if len(ref) > 16:
            raise MiroDataError(f"Invoice number '{ref}' longer than 16 characters (SAP Reference)")
        # check DB data now, so a bad invoice stops before anything is typed
        if c.enter_plant and not business_place(inv):
            raise MiroDataError("business_place / plant_code is empty in the database - "
                                "needed for Business Place / Section")
        if c.enter_tax_code and not tax_code(inv):
            raise MiroDataError("tax_code is empty in the database (invoices.tax_code)")

        self.s.set_field("INVFO-BLDAT", date)
        self.s.set_field("INVFO-XBLNR", ref)
        if c.enter_currency and inv.get("currency"):
            self.s.set_field("INVFO-WAERS", str(inv["currency"]).strip())
        self.s.enter()
        self.handle_messages("header")
        self.note(f"Header: date {date}, reference {ref}")

    def fill_tax_and_plant(self, inv: dict) -> None:
        """Basic data part 2 - AFTER the PO is entered (SAP overwrites the header tax code with
        the PO default, e.g. I0, when the PO is loaded). Same order as the SAP recording:
        Calculate tax, Tax code, Business Place, Section, Text -> Enter -> tax code verified."""
        c = self.cfg
        self.raise_if_already_entered("tax / business place", wait=0.0)   # already in SAP -> stop before any table work
        plant = business_place(inv)
        text = ""
        if c.enter_item_text:
            # SHORT TEXT of the MIRO item row that belongs to the invoice GRN (the correct line item) - NOT the
            # first row that happens to be visible. Falls back to the first invoice line only if no row matches.
            text = self._text_from_grn_row(inv)
            if not text:
                for line in inv.get("lines") or []:
                    text = str(line.get("item") or "").strip()
                    if text:
                        break
            text = text[:50]                                  # SGTXT is 50 characters

        self.select_tab("HEADER_TOTAL")
        if c.calculate_tax:
            self.s.set_field("INVFO-XMWST", True)
        tax = tax_code(inv) if c.enter_tax_code else ""
        if tax:
            self.set_tax_code(tax)
        if c.enter_plant:
            self.s.set_field("INVFO-BUPLA", plant)
            self.s.set_field("INVFO-SECCO", plant)
        if text:
            self.s.set_field("INVFO-SGTXT", text)
        self.s.enter()
        self.handle_messages("tax / business place")
        if tax:
            self.ensure_tax_code(tax)
        self.note(f"Tax code {tax or '-'}, business place {plant or '-'}, text '{text}'")
        if c.collapse_header and not self.collapsed:
            if self.s.press_name("RM08M-HEADER_COLLAPSE", required=False):
                self.collapsed = True

    def ensure_tax_code(self, code: str) -> None:
        """After an Enter SAP may put the PO default tax code back - set it again once."""
        self.select_tab("HEADER_TOTAL")
        combo = self.s.find_name("INVFO-MWSKZ", types=("GuiComboBox", "GuiCTextField"))
        got = str(getattr(combo, "Key", "") or "").strip().upper()
        if got == code:
            return
        self.note(f"Tax code changed by SAP to '{got}' - setting {code} again")
        self.set_tax_code(code)
        self.s.enter()
        self.handle_messages("tax code")
        combo = self.s.find_name("INVFO-MWSKZ", types=("GuiComboBox", "GuiCTextField"))
        got = str(getattr(combo, "Key", "") or "").strip().upper()
        if got != code:
            raise SapError(f"SAP keeps tax code '{got}' instead of '{code}'")

    def set_tax_code(self, code: str) -> None:
        """Basic data: Tax code combo (cmbINVFO-MWSKZ).key = 'I3' - as in the SAP recording."""
        combo = self.s.find_name("INVFO-MWSKZ", types=("GuiComboBox", "GuiCTextField"))
    @staticmethod
    def _changeable(el) -> bool:
        try:
            return bool(el.Changeable)
        except Exception:
            return True                                       # property not available -> try and see

    def set_tax_code(self, code: str) -> None:
        """Basic data: Tax code combo (cmbINVFO-MWSKZ).key = 'I3' - as in the SAP recording."""
        combo = self.s.find_name("INVFO-MWSKZ", types=("GuiComboBox", "GuiCTextField"))
        if not self._changeable(combo):
            # 'Calculate tax' was just ticked: SAP makes the tax code field input-ready only after a round trip
            self.note("Tax code field is read-only - pressing Enter so SAP enables it")
            self.s.enter()
            self.handle_messages("tax code")
            combo = self.s.find_name("INVFO-MWSKZ", types=("GuiComboBox", "GuiCTextField"))
            if not self._changeable(combo):
                raise SapError("Tax code field (INVFO-MWSKZ) stays read-only even after Enter - SAP does not allow "
                               "a tax code on this PO / screen variant (is 'Calculate tax' ticked?)")
        entries = []
        try:
            for i in range(combo.Entries.Count):
                e = combo.Entries.ElementAt(i)
                entries.append(str(e.Key).strip())
        except Exception:
            pass
        if entries and code not in entries:
            raise MiroDataError(f"Tax code '{code}' from the database is not in the MIRO tax code list "
                                f"{entries}")
        try:
            self.s.set_field("INVFO-MWSKZ", code)
        except Exception as e:
            raise SapError(f"Could not set tax code '{code}': {e}")
            if "readonly" not in str(e).lower() and "read-only" not in str(e).lower():
                raise SapError(f"Could not set tax code '{code}': {e}")
            self.note("Tax code was read-only - pressing Enter once and trying again")
            try:
                self.s.enter()
                self.handle_messages("tax code")
                self.s.set_field("INVFO-MWSKZ", code)
            except Exception as e2:
                raise SapError(f"Could not set tax code '{code}': {e2}")
        self.s.wait_ready()
        combo = self.s.find_name("INVFO-MWSKZ", types=("GuiComboBox", "GuiCTextField"))
        got = str(getattr(combo, "Key", "") or getattr(combo, "Text", "") or "").strip().upper()
        if got != code:
            raise SapError(f"Tax code not taken by SAP: wanted '{code}', field shows '{got}'. "
                           f"List: {entries}")
        self.s._show(combo, f"Tax code OK: {code}")

    # ------------------------------------------------------------ PO
    def enter_po(self, po: str) -> None:
        po = str(po or "").strip()
        if not po:
            raise MiroDataError("PO number is empty")
        ref_type = self.s.find_name("RM08M-REFERENZBELEGTYP", types=("GuiComboBox",), required=False)
        if ref_type is not None and str(ref_type.Key) != "1":
            ref_type.Key = "1"                                 # 1 = Purchase Order / Scheduling Agreement
            self.s.wait_ready()
        self.s.set_field("RM08M-EBELN", po)
        self.s.enter()
        self.handle_messages("purchase order")
        # After PO entry SAP may show a full-screen message display (SAPMSSY0/120 or similar)
        # or an ABAP runtime error page. Detect and handle.
        for _ in range(3):
            info = self.s.screen_info()
            txn = self.s.transaction().upper()
            if "SAPMSSY0" in info or (txn not in ("MIRO", "") and "MRM" not in info and not self.s.popup_open()):
                _, stxt = self.s.status()
                # Check for ABAP error first - this is a hard stop
                self.check_for_abap_error("purchase order")
                self.note(f"[purchase order] SAP showed message screen ({info}): {stxt} - pressing Enter to continue")
                self.s.enter()
                self.s.wait_ready()
                self.handle_messages("purchase order after message screen")
            else:
                break

    # ------------------------------------------------------------ amount / balance
    def enter_amount(self, inv: dict) -> float:
        """Basic data: Amount = invoice total, Enter, return the MIRO balance."""
        total = float(inv.get("total") or 0)
        if total <= 0:
            raise MiroDataError("Invoice total is 0 / empty in the database")
        self.select_tab("HEADER_TOTAL")
        self.s.set_field("INVFO-WRBTR", format_sap_amount(total, self.cfg.sap_decimal_sep))
        self.s.enter()
        self.handle_messages("amount")
        if self.cfg.enter_tax_code and tax_code(inv):
            self.ensure_tax_code(tax_code(inv))
        bal = self.balance()
        if bal is None:
            raise SapError(f"Balance field {self.cfg.balance_field} not found")
        self.note(f"Amount {total:,.2f} entered, balance {bal:,.2f}")
        return bal

    def settle_balance(self, inv: dict, balance: float) -> float:
        """Balance 0 -> nothing to do. Otherwise Details tab: Doc. Type by plant,
        Unpl. Del. Csts = balance, Enter, balance must now be 0. Returns the unplanned amount."""
        c = self.cfg
        if abs(balance) <= c.balance_tolerance:
            self.s._show(None, f"Balance {balance:,.2f} = OK, invoice total matches")
            return 0.0
        charges = extra_charges(inv)
        if charges > 0 and abs(balance) > c.max_unplanned_cost:   # raw material whose GR does NOT contain the charges
            return self._settle_charges(inv, balance, charges)
        if abs(balance) > c.max_unplanned_cost:
            raise MiroDataError(f"Balance {balance:,.2f} is more than MIRO_MAX_UNPLANNED_COST "
                                f"{c.max_unplanned_cost:,.2f} - not booked as unplanned delivery costs")

        self.s._show(None, f"Balance {balance:,.2f} not zero -> Details tab, Unpl. Del. Csts")
        self.select_tab("HEADER_FI")
        self.set_doc_type(inv)
        self.s.set_field("INVFO-BEZNK", format_sap_amount(balance, c.sap_decimal_sep))
        self.s.enter()
        self.handle_messages("unplanned delivery costs")
        after = self.balance()
        if after is None or abs(after) > c.balance_tolerance:
            raise MiroDataError(f"Balance still {after:,.2f} after Unpl. Del. Csts {balance:,.2f} "
                                f"(tax on delivery costs?) - check manually")
        self.note(f"Unpl. Del. Csts {balance:,.2f} entered, balance now {after:,.2f}")
        return balance

    def _settle_charges(self, inv: dict, balance: float, charges: float) -> float:
        """Raw material invoice with Freight / Loading and Packing (/ Insurance) whose GRN rows do NOT contain them (usually they do: PO price incl. charges, then nothing is needed here): the MIRO
        balance after the amount is entered is exactly these charges (plus the GST on them). They are booked as
        Unpl. Del. Csts on the Details tab: first the net charges (SAP calculates the tax on them); when a rest is left (round-off, or
        SAP did not add tax) the amount is corrected by that rest. The balance must end at 0, never a different amount is booked."""
        c = self.cfg
        parts = charge_parts(inv)
        text = ", ".join(f"{k} {v:,.2f}" for k, v in parts.items())
        top = charges * 1.30 + c.max_unplanned_cost            # charges + GST (up to 28 %) + rounding
        if balance < charges * 0.99 - c.max_unplanned_cost or balance > top:
            raise MiroDataError(f"Balance {balance:,.2f} does not match the invoice charges {charges:,.2f} ({text}) - "
                                f"the amount / GRN rows / charges must be checked manually; nothing booked as unplanned costs")
        self.s._show(None, f"Balance {balance:,.2f} = charges {charges:,.2f} ({text}) -> Details tab, Unpl. Del. Csts")
        self.select_tab("HEADER_FI")
        self.set_doc_type(inv)
        entered = charges
        self.s.set_field("INVFO-BEZNK", format_sap_amount(charges, c.sap_decimal_sep))
        self.s.enter()
        self.handle_messages("unplanned delivery costs (charges)")
        after = self.balance()
        for _ in range(2):                                     # a rest is left (tax on the charges / round-off): correct the amount once or twice
            if after is None or abs(after) <= c.balance_tolerance or after < 0 or entered <= 0:
                break
            factor = (balance - after) / entered               # how much one rupee of costs moved the balance (1.0 = no tax, ~1.18 = with GST)
            if factor < 0.5:
                break
            entered = round(entered + after / factor, 2)
            self.s.set_field("INVFO-BEZNK", format_sap_amount(entered, c.sap_decimal_sep))
            self.s.enter()
            self.handle_messages("unplanned delivery costs (corrected)")
            after = self.balance()
        if after is None or abs(after) > c.balance_tolerance:
            raise MiroDataError(f"Balance still {after if after is not None else '?'} after Unpl. Del. Csts {entered:,.2f} "
                                f"(charges {charges:,.2f}: {text}) - check manually")
        self.note(f"Unpl. Del. Csts {entered:,.2f} entered for the invoice charges ({text}), balance now {after:,.2f}")
        return entered

    def set_doc_type(self, inv: dict) -> str:
        """Details tab: Doc. Type from MIRO_DOC_TYPE_BY_PLANT; else an entry whose text contains
        the plant code; else leave SAP's default."""
        """Details tab: Doc. Type. The SAP drop-down shows DESCRIPTIONS ("Invoice - R'gaon R1"), so the entry is
        found by the description stored on the invoice (invoices.doc_type_desc, from the dashboard's document-type
        master for the plant) - or by the key invoices.doc_type (X1 ...). Only when the invoice carries neither
        the old rules apply: MIRO_DOC_TYPE_BY_PLANT, else an entry whose text contains the plant code."""
        plant = business_place(inv)
        combo = self.s.find_name("INVFO-BLART", types=("GuiComboBox",), required=False)
        if combo is None:
            raise SapError("Doc. Type (INVFO-BLART) not found on Details tab")
        entries = []
        try:
            for i in range(combo.Entries.Count):
                e = combo.Entries.ElementAt(i)
                entries.append((str(e.Key).strip(), str(e.Value).strip()))
        except Exception:
            pass
        want_key = str(inv.get("doc_type") or "").strip()
        want_desc = str(inv.get("doc_type_desc") or "").strip()
        if want_key or want_desc:
            key = pick_doc_type(entries, want_key, want_desc)
            if not key:
                raise SapError(f"Doc. Type '{want_desc or want_key}' (key {want_key or '?'}, plant {plant}) is not in "
                               f"the SAP drop-down - check the dashboard document-type master. "
                               f"Available: {[v for _, v in entries][:40]}")
            self.s.set_field("INVFO-BLART", key)
            self.note(f"Doc. Type {key} '{want_desc or want_key}' for plant {plant} (from the invoice)")
            return key
        key = self.cfg.doc_type_for_plant(plant)
        if not key and plant:
            hits = [k for k, v in entries if plant in v or plant == k]
            key = hits[0] if len(hits) == 1 else ""
        if not key:
            self.note(f"Doc. Type: invoice has no doc_type and no mapping for plant {plant} - kept '{combo.Value}'. "
                      f"Available: {entries}")
            self.s._show(combo, f"Doc. Type kept '{combo.Value}' (no mapping for plant {plant})")
            return ""
        if entries and key not in [k for k, _ in entries]:
            raise SapError(f"Doc. Type '{key}' (plant {plant}) is not in the list: {entries}")
        self.s.set_field("INVFO-BLART", key)
        self.note(f"Doc. Type {key} for plant {plant}")
        return key

    def fill_details(self, inv: dict) -> str:
        """Details tab, always: Doc. Type of the invoice's plant (before the balance is settled / saved).
        Then back to Basic data."""
        self.select_tab("HEADER_FI")
        key = self.set_doc_type(inv)
        self.select_tab("HEADER_TOTAL")
        return key

    # ------------------------------------------------------------ simulate
    def simulate(self) -> str:
        """Press Simulate, read the result, close the simulation window. Raises on SAP errors."""
        btn = self.s.find(self.cfg.simulate_button, required=False)
        if btn is None:
            raise SapError(f"Simulate button {self.cfg.simulate_button} not found")
        self.s._show(btn, "Press Simulate")
        btn.Press()
        self.s.wait_ready()
        info = ""
        for _ in range(4):
            if not self.s.popup_open():
                break
            ptxt = self.s.popup_text()
            info = info or ptxt
            self.note(f"[simulate] window: {ptxt}")
            if self.cfg.step_delay > 0:
                import time as _t
                _t.sleep(self.cfg.step_delay * 2)              # let the person look at it
            self.s.vkey(12, wnd=1)                             # close simulation (Cancel/Back)
        if self.s.popup_open():
            raise SapError("Simulation window did not close")
        mt, txt = self.s.status()
        if mt in ("E", "A"):
            raise SapError(f"[simulate] SAP error: {txt}")
        if txt:
            self.note(f"[simulate] {mt}: {txt}")
        return info or txt

    # ------------------------------------------------------------ item table
    def _table(self):
        return self.s.find_name(TABLE, types=("GuiTableControl",))

    def _columns(self, table) -> dict:
        """field name / title -> column index, read from the cells of the first row."""
        cols = {}
        for ci in range(table.Columns.Count):
            try:
                name = str(table.GetCell(0, ci).Name or "")
            except Exception:
                name = ""
            try:
                title = str(table.Columns.ElementAt(ci).Title or "")
            except Exception:
                title = ""
            if name:
                cols.setdefault(name.upper(), ci)
            if title:
                cols.setdefault("TITLE:" + title.strip().upper(), ci)
        return cols

    def _col(self, cols: dict, field: str, *titles: str, required: bool = True):
        if field.upper() in cols:
            return cols[field.upper()]
        for t in titles:
            for k, v in cols.items():
                if k.startswith("TITLE:") and t.upper() in k:
                    return v
        if required:
            raise SapError(f"Column {field} ({'/'.join(titles)}) not visible in the MIRO item table. "
                           f"Choose an item-list layout that shows it (layout 'All information').")
        return None

    def _scroll_to(self, position: int):
        table = self._table()
        sb = table.VerticalScrollbar
        pos = max(0, min(position, int(sb.Maximum)))
        if int(sb.Position) != pos:
            sb.Position = pos
            self.s.wait_ready()
            table = self._table()                              # control is rebuilt after scrolling
        return table, pos

    def _cell(self, table, row: int, col) -> str:
        if col is None:
            return ""
        try:
            return str(table.GetCell(row, col).Text or "").strip()
        except Exception:
            try:                                               # column scrolled away horizontally
                table.HorizontalScrollbar.Position = col
                self.s.wait_ready()
                return str(self._table().GetCell(row, col).Text or "").strip()
            except Exception:
                return ""

    def _read_col(self, table, col, n: int) -> list[str]:
        """Text of the first n visible rows of one column. Scrolls horizontally at most once."""
        if col is None:
            return [""] * n
        def grab(t):
            return [str(t.GetCell(r, col).Text or "").strip() for r in range(n)]
        try:
            return grab(table)
        except Exception:
            pass
        try:
            table.HorizontalScrollbar.Position = col
            self.s.wait_ready()
            return grab(self._table())
        except Exception:
            return [self._cell(self._table(), r, col) for r in range(n)]       # old cell-by-cell fallback

    def read_rows(self, grn: str = "", only: "set[int] | None" = None, first: bool = False,
                  with_blank_ref: bool = False) -> list[MiroRow]:
        """Read the MIRO item table.
        grn  : fast mode for 500+ row tables - the PO / Reference Document columns are read for EVERY row, the
               heavy columns (amount, qty, text, HSN) only for rows whose Reference Document == grn.
        only : read just these row indexes (e.g. the selected rows when the HSN is checked) - windows without
               such a row are not even scrolled to.
        first: with grn - stop scrolling as soon as a row of that GRN has been read (no need to walk 500 rows).
        with_blank_ref: also read the heavy columns of rows WITHOUT a Reference Document - the Freight / Packing / Insurance rows
               of a raw material invoice carry no GRN and are found by amount + text (then `first` is not used: they stand below the GRN rows)."""
        table, _ = self._scroll_to(0)
        self.s._show(table, "Reading MIRO item table (Reference Document column)")
        cols = self._columns(table)
        c = self.cfg
        i_ref = self._col(cols, c.col_ref_doc, "REFERENCE DOC", "REF. DOC", "REF.DOC")
        i_po = self._col(cols, c.col_po, "PURCHASING DOC", "PURCHASE ORDER", required=False)
        i_item = self._col(cols, c.col_po_item, "ITEM", required=False)
        i_amt = self._col(cols, c.col_amount, "AMOUNT")
        i_qty = self._col(cols, c.col_quantity, "QUANTITY", required=False)
        i_txt = self._col(cols, c.col_item_text, "SHORT TEXT", required=False)
        i_hsn = self._col(cols, c.col_hsn, "HSN", required=False)
        want = str(grn or "").strip().lstrip("0")

        total = int(table.RowCount)
        visible = max(1, int(table.VisibleRowCount))
        rows: dict[int, MiroRow] = {}
        start = 0
        windows = 0
        self.raise_if_already_entered("before reading item rows", wait=0.0)
        while start < total:
            if only is not None and not any(start <= i < start + visible for i in only):
                start += visible
                continue
            if windows % 4 == 0:                           # SAP may show 'invoice already entered' only after the items loaded
                self.raise_if_already_entered("reading item rows", wait=0.0)
            windows += 1
            table, pos = self._scroll_to(start)
            n = min(visible, total - pos)
            # column by column: a column that is scrolled away horizontally is brought into view ONCE per window
            # (reading cell by cell scrolled for every cell - far too slow for 500 rows)
            refs = self._read_col(table, i_ref, n)
            pos_col = self._read_col(table, i_po, n)
            if want:
                hit = [r for r in range(n) if str(refs[r] or "").strip().lstrip("0") == want
                       or (with_blank_ref and not str(refs[r] or "").strip() and str(pos_col[r] or "").strip())]
                blank = [""] * n
                if hit:
                    heavy = {name: self._read_col(table, ci, n) for name, ci in
                             (("po_item", i_item), ("amount", i_amt), ("quantity", i_qty),
                              ("text", i_txt), ("hsn", i_hsn))}
                else:
                    heavy = {k: blank for k in ("po_item", "amount", "quantity", "text", "hsn")}
            else:
                heavy = {name: self._read_col(table, ci, n) for name, ci in
                         (("po_item", i_item), ("amount", i_amt), ("quantity", i_qty),
                          ("text", i_txt), ("hsn", i_hsn))}
            table = self._table()
            self.s._show(None, f"Reading item rows {min(pos + n, total)}/{total}")      # heartbeat: the dashboard's stall watchdog sees output
            for r in range(n):
                idx = pos + r
                if idx in rows or (only is not None and idx not in only):
                    continue
                row = MiroRow(
                    index=idx,
                    po=pos_col[r],
                    po_item=heavy["po_item"][r],
                    ref_doc=refs[r],
                    amount=parse_sap_number(heavy["amount"][r], c.sap_decimal_sep),
                    quantity=parse_sap_number(heavy["quantity"][r], c.sap_decimal_sep),
                    text=heavy["text"][r],
                    hsn=heavy["hsn"][r])
                if row.po or row.ref_doc or row.amount:
                    rows[idx] = row
            if first and want and not with_blank_ref and any(str(r.ref_doc or "").strip().lstrip("0") == want for r in rows.values()):
                break
            start = pos + visible
        self._scroll_to(0)
        out = [rows[k] for k in sorted(rows)]
        self.note(f"MIRO item table: {len(out)} rows, GRNs: "
                  f"{sorted({r.ref_doc for r in out if r.ref_doc})}")
        return out

    def raise_if_already_entered(self, stage: str, wait: float = 3.0) -> None:
        """The invoice is already in SAP when MIRO says 'Check if invoice already entered under journal entry N YYYY'.
        Polls the status bar / popup for a short time (SAP may still be loading the PO items) and stops AT ONCE with a
        duplicate error - no tax step, no item rows are touched afterwards (that is what crashed SAP)."""
        import time as _t
        end = _t.monotonic() + max(0.0, wait)
        while True:
            msg = self.already_entered_message()
            if msg:
                self.note(f"[{stage}] SAP: {msg} - invoice is already posted in SAP, no line items are checked")
                raise MiroDataError(f"SAP duplicate-invoice: {msg}")
            if _t.monotonic() >= end:
                return
            _t.sleep(0.5)

    def already_entered_message(self) -> str:
        """Text of a 'invoice already entered / duplicate' message that SAP is showing right now (status bar or
        popup) - '' when there is none. Nothing is pressed. Used to skip the line-item work for an invoice that
        is already in SAP."""
        try:
            if self.s.popup_open():
                t = self.s.popup_text()
                if is_timeout_message(t):
                    raise SapTimeoutError(f"SAP timeout message: {t}")
                if is_duplicate_message(t):
                    return t
            _, txt = self.s.status()
            if is_timeout_message(txt):
                raise SapTimeoutError(f"SAP timeout message: {txt}")
            return txt if is_duplicate_message(txt) else ""
        except SapTimeoutError:
            raise
        except Exception:
            return ""

    def select_rows(self, indexes: list[int]) -> None:
        if not self.s.press_name("DESELECT_ALL", required=False):
            raise SapError("'Deselect all' button not found in MIRO item list")
        for n_done, idx in enumerate(sorted(indexes)):
            if n_done % 5 == 0:
                self.raise_if_already_entered("selecting item rows", wait=0.0)
            table, _ = self._scroll_to(idx)
            self.s._show(None, f"Tick item row {idx + 1}")
            table.GetAbsoluteRow(idx).Selected = True
        self._scroll_to(0)
        self.s.enter()
        self.handle_messages("line selection")
        # verify what SAP really has selected
        got = self.selected_indexes()
        if sorted(got) != sorted(indexes):
            raise SapError(f"Row selection mismatch: wanted {sorted(i + 1 for i in indexes)}, "
                           f"SAP has {sorted(i + 1 for i in got)}")

    def refresh_items(self, plan_rows: list) -> list[MiroRow]:
        """Press Refresh in the item list: SAP drops every NOT selected row. Then read the table
        again and make sure exactly the GRN rows are left (same count, GRN, amount) and selected.
        Returns the rows with their NEW row numbers."""
        if not self.s.press_name("REFRESH", required=False):
            raise SapError("Refresh button (btnREFRESH) not found in MIRO item list")
        self.handle_messages("refresh items")
        rows = self.read_rows()
        want_grn = {r.ref_doc.strip().lstrip("0") for r in plan_rows}
        got_grn = {r.ref_doc.strip().lstrip("0") for r in rows}
        want_amt = round(sum(r.amount for r in plan_rows), 2)
        got_amt = round(sum(r.amount for r in rows), 2)
        if len(rows) != len(plan_rows) or got_grn != want_grn or abs(got_amt - want_amt) > 0.01:
            raise SapError(f"After Refresh the item list is not as expected: {len(rows)} rows, "
                           f"GRN {sorted(got_grn)}, {got_amt:,.2f} (expected {len(plan_rows)} rows, "
                           f"GRN {sorted(want_grn)}, {want_amt:,.2f})")
        sel = self.selected_indexes()
        if sel != [r.index for r in rows]:
            self.note(f"After Refresh selected rows {[i + 1 for i in sel]} - selecting all again")
            self.select_rows([r.index for r in rows])
        self.note(f"Refresh: {len(rows)} GRN row(s) left in the item list")
        return rows

    def update_hsn(self, changes: dict) -> None:
        """Type the DB HSN into the HSN/SAC cell of the given rows, Enter, then read back."""
        if not changes:
            return
        table, _ = self._scroll_to(0)
        col = self._col(self._columns(table), self.cfg.col_hsn, "HSN")
        for idx in sorted(changes):
            table, pos = self._scroll_to(idx)
            r = idx - pos
            try:
                cell = table.GetCell(r, col)
            except Exception:
                table.HorizontalScrollbar.Position = col            # column far to the right
                self.s.wait_ready()
                table = self._table()
                cell = table.GetCell(r, col)
            self.s._show(cell, f"Row {idx + 1}: HSN '{str(cell.Text).strip()}' -> {changes[idx]}")
            try:
                cell.Text = changes[idx]
            except Exception as e:
                raise SapError(f"HSN cell of row {idx + 1} cannot be changed (read-only?): {e}")
        try:
            table.HorizontalScrollbar.Position = 0
        except Exception:
            pass
        self._scroll_to(0)
        self.s.enter()
        self.handle_messages("HSN change")
        got = {r.index: r.hsn for r in self.read_rows()}
        wrong = {i: got.get(i) for i, v in changes.items()
                 if re.sub(r"\D", "", str(got.get(i) or "")) != v}
        if wrong:
            raise SapError(f"HSN not taken by SAP for rows {[i + 1 for i in wrong]}: {wrong}")
        self.note(f"HSN changed: { {i + 1: v for i, v in changes.items()} }")

    def selected_indexes(self) -> list[int]:
        table, _ = self._scroll_to(0)
        total, visible = int(table.RowCount), max(1, int(table.VisibleRowCount))
        out, start = set(), 0
        while start < total:
            table, pos = self._scroll_to(start)
            for r in range(visible):
                idx = pos + r
                if idx < total:
                    try:
                        if table.GetAbsoluteRow(idx).Selected:
                            out.add(idx)
                    except Exception:
                        pass
            start = pos + visible
        self._scroll_to(0)
        return sorted(out)

    # ------------------------------------------------------------ balance / save
    def balance(self) -> float | None:
        el = self.s.find_name(self.cfg.balance_field, types=("GuiTextField", "GuiCTextField"),
                              required=False)
        if el is None:
            return None
        return parse_sap_number(str(el.Text or ""), self.cfg.sap_decimal_sep)

    def post(self, _retry_doc_type: bool = False) -> tuple[str, str]:
        """Ctrl+S. Returns (document_number, status_text). Raises SapError if SAP refused.
        Every popup is logged AND printed (so the console shows what SAP said), its text is searched for the
        document number, and the status bar is re-read after each popup."""
        self.s.vkey(11)
        popup_doc = ""
        seen: list[str] = []
        mt, txt = "", ""
        for _ in range(6):
            if not self.s.popup_open():
                break
            ptxt = self.s.popup_text()
            seen.append(ptxt)
            self.note(f"[post] popup: {ptxt}")
            log.info("[post] SAP popup after Save: %s", ptxt)
            if is_duplicate_message(ptxt) and self.cfg.stop_on_duplicate_warning:
                self.s.vkey(12, wnd=1)                          # cancel the popup
                raise MiroDataError(f"SAP duplicate-invoice warning at posting: {ptxt}")
            want = wrong_doc_type(ptxt)
            if want:                                            # SAP: "Doc Type Is Incorrect Please Maintain as X0"
                self.s.vkey(12, wnd=1)                          # Cancel - nothing is saved
                if _retry_doc_type:
                    raise MiroDataError(f"SAP Doc. Type still incorrect after setting {want}. SAP said: {ptxt}")
                self._apply_sap_doc_type(want, ptxt)
                return self.post(_retry_doc_type=True)
            # the document number can be shown in the popup - read it before Enter closes it
            popup_doc = extract_document_number(ptxt, strict=True) or popup_doc
            self.s.enter(1)
            mt, txt = self.s.status()
            if mt in ("E", "A") and not popup_doc:
                raise SapError(f"[post] SAP refused posting: {txt} (popup: {ptxt})")
        mt, txt = self.s.status()
        doc = extract_document_number(txt) or popup_doc
        if mt in ("E", "A"):
            raise SapError(f"[post] SAP refused posting: {txt}")
        if not doc:
            # SAP sometimes fills the status bar a moment after the last popup closes
            try:
                import time
                time.sleep(1.5)
                mt, txt = self.s.status()
                doc = extract_document_number(txt)
            except Exception:
                pass
        if doc:
            if popup_doc and not extract_document_number(txt):
                self.note(f"[post] document number {doc} (from popup)")
            txt = txt or f"Document {doc} posted"
            if not extract_journal_number(txt):                  # the journal entry may be in the popup text only
                jn = extract_journal_number(" ".join(seen))
                if jn:
                    txt = f"{txt} (Journal Entry: {jn})"
            return doc, txt
        detail = f"status[{mt}]='{txt}'" + (f"; popups={seen}" if seen else "; no popup")
        self.note(f"[post] no document number found: {detail}")
        log.warning("[post] no document number found after Save: %s", detail)
        return "", detail

    def _apply_sap_doc_type(self, key: str, ptxt: str) -> None:
        """SAP named the Doc. Type it wants -> set exactly that on the Details tab (once), then post again."""
        self.select_tab("HEADER_FI")
        combo = self.s.find_name("INVFO-BLART", types=("GuiComboBox",), required=False)
        if combo is None:
            raise SapError("Doc. Type (INVFO-BLART) not found on Details tab")
        keys = []
        try:
            keys = [str(combo.Entries.ElementAt(i).Key).strip().upper() for i in range(combo.Entries.Count)]
        except Exception:
            pass
        if keys and key.upper() not in keys:
            raise MiroDataError(f"SAP Doc. Type incorrect: SAP requires {key} but it is not in the drop-down "
                                f"{keys[:40]}. SAP said: {ptxt}")
        old = str(getattr(combo, "Key", "") or "")
        self.s.set_field("INVFO-BLART", key)
        self.note(f"[post] SAP said Doc. Type must be {key} (was {old or '?'}) - changed, posting again")
        log.warning("[post] Doc. Type changed %s -> %s as SAP required", old, key)
        self.select_tab("HEADER_TOTAL")

    def park(self) -> tuple[str, str]:
        self.s.select_menu(*[p.strip() for p in self.cfg.park_menu.split(">")])
        for _ in range(3):
            if not self.s.popup_open():
                break
            self.note(f"[park] popup: {self.s.popup_text()}")
            self.s.enter(1)
        mt, txt = self.s.status()
        doc = extract_document_number(txt)
        if mt == "S" and doc:
            return doc, txt
        popup_doc = ""
        for _ in range(3):
            if not self.s.popup_open():
                break
            ptxt = self.s.popup_text()
            self.note(f"[park] popup: {ptxt}")
            popup_doc = extract_document_number(ptxt, strict=True) or popup_doc
            self.s.enter(1)
        mt, txt = self.s.status()
        doc = extract_document_number(txt) or popup_doc
        if mt in ("S", "I", "") and doc:
            return doc, txt or f"Document {doc} parked"
        if mt in ("E", "A"):
            raise SapError(f"[park] SAP refused parking: {txt}")
        return "", txt

    # ---------------------------------------------------------- GRN line text / withholding tax
    def _text_from_grn_row(self, inv: dict) -> str:
        """SHORT TEXT of the MIRO item row whose Reference Document equals the invoice GRN.
        Reads the table cells (nothing is selected or copied by position); "" when no row matches."""
        from .matching import norm_doc
        grn = norm_doc(inv.get("grn_number") or "")
        if not grn:
            return ""
        opened = False
        try:
            if self.cfg.collapse_header and not self.collapsed:       # a collapsed header shows many more item rows
                opened = bool(self.s.press_name("RM08M-HEADER_COLLAPSE", required=False))
                if opened:
                    self.collapsed = True
            for r in self.read_rows(grn=grn, first=True):
                if norm_doc(r.ref_doc) == grn and str(r.text or "").strip():
                    self.note(f"Item text taken from MIRO row {r.index + 1} (GRN {grn})")
                    return str(r.text).strip()
            self.note(f"No MIRO row with GRN {grn} has a text - using the invoice line text")
        except (SapTimeoutError, MiroDataError):
            raise
        except Exception as exc:
            log.warning("_text_from_grn_row: %s", exc)
        finally:
            if opened:
                try:
                    self.expand_header()                              # the header fields are filled next
                except Exception as exc:
                    log.warning("expand header after the text lookup failed: %s", exc)
        return ""

    _WT_TAB = "wnd[0]/usr/subHEADER_AND_ITEMS:SAPLMR1M:6005/tabsHEADER/tabpHEADER_WT"
    _WT_TBL = (_WT_TAB + "/ssubHEADER_SCREEN:SAPLFDCB:0080/subSUB_WT:SAPLFWTD:0120/tblSAPLFWTDWT_DIALOG")
    _WT_CELL = _WT_TBL + "/ctxtACWT_ITEM-WT_WITHCD[1,{row}]"       # WTax code cell of the SAP recording
    _WT_KEEP_CODE = "J0"          # WTax code of 194Q (TDS on purchase)

    @staticmethod
    def _wt_com(what: str, fn):
        """Run one SAP call of the withholding tax step; a failure names the call in the log."""
        try:
            return fn()
        except (SapError, MiroDataError):
            raise
        except Exception as exc:
            raise SapError(f"Withholding tax: {what} failed - {type(exc).__name__}: {exc}") from exc

    def _wt_rows(self) -> list[dict]:
        """Rows of the Withholding tax table: {row, name, code}.
        Rows are found by probing the recording's cell id [1,<row>] - no RowCount / VisibleRowCount needed."""
        tbl = self.s.find(self._WT_TBL, required=False)
        out = []
        for row in range(30):
            cell = self.s.find(self._WT_CELL.format(row=row), required=False)
            if cell is None:
                break
            # SAP shows an empty input as underscores ("__"): that is "no code", not a code to clear
            code = self._wt_com(f"read WTax code of row {row}",
                                lambda c=cell: re.sub(r"[_\s]", "", str(c.Text or "")))
            name = ""
            if tbl is not None:
                try:
                    name = str(tbl.GetCell(row, 0).Text or "").strip()      # "194Q - TDS on Pur..."
                except Exception:
                    name = ""                                                # then the code J0 decides
            out.append({"row": row, "name": name, "code": code})
        return out

    @staticmethod
    def _wt_is_194q(r: dict) -> bool:
        return "194Q" in r["name"].upper() or (not r["name"] and r["code"] == MiroScreen._WT_KEEP_CODE)

    @staticmethod
    def _wt_is_keep(r: dict, keep: str) -> bool:
        """The line of the withholding tax type to keep. 194Q keeps its old rule (name or code J0); other types
        (194C for subcontract invoices) are recognised by the type in the line's name."""
        if keep.upper() == "194Q":
            return MiroScreen._wt_is_194q(r)
        return keep.upper() in r["name"].upper()

    def handle_withholding_tax(self, keep: str = "194Q") -> None:
        """Withholding tax tab: keep ONLY the `keep` TDS line (194Q for material invoices, 194C for subcontract
        invoices), clear the WTax code of every other line.
        Same SAP calls as the recording: select tab tabpHEADER_WT; for each other row
        ctxtACWT_ITEM-WT_WITHCD[1,<row>] .text = "" / .setFocus / .caretPosition = 0.
        Raises MiroDataError when the 194Q line is not there at the end (nothing may be posted then)."""
        # The recording's ids use subscreen 6005 = header EXPANDED. After the item selection the header is collapsed
        # (6006), where the tab strip does not exist - so open it first and collapse it again at the end.
        self._wt_com("expand header", self.expand_header)
        tab = self.s.find(self._WT_TAB, required=False)
        if tab is None:
            raise SapError(f"Withholding tax tab not found in MIRO ({self.s.screen_info()})")
        self._wt_com("select Withholding tax tab", tab.Select)
        self.s.wait_ready()
        self.note("Withholding tax tab open")
        rows = self._wt_rows()
        self.note("Withholding tax lines: " + (", ".join(f"[{r['row']}] {r['name'] or '?'} = '{r['code']}'" for r in rows) or "none"))
        removed = []
        for r in rows:
            if self._wt_is_keep(r, keep) or (not r["name"] and not r["code"]):
                continue
            cell = self.s.find(self._WT_CELL.format(row=r["row"]))
            n = r["row"]
            def _set(c=cell):
                c.Text = ""                                    # recording: .text = ""
            def _focus(c=cell):
                c.SetFocus()                                   # recording: .setFocus
            def _caret(c=cell):
                c.CaretPosition = 0                            # recording: .caretPosition = 0
            self._wt_com(f"clear WTax code of row {n}", _set)
            self._wt_com(f"focus WTax code cell of row {n}", _focus)
            try:
                self._wt_com(f"caret of row {n}", _caret)
            except SapError as exc:                            # cosmetic only - the code is already cleared
                self.note(f"(ignored) {exc}")
            removed.append(r["name"] or r["code"])
        if removed:
            self._wt_com("press Enter", self.s.enter)
            self._wt_com("handle SAP messages", lambda: self.handle_messages("withholding tax"))
            self.note(f"Withholding tax: cleared {removed}")
        left = self._wt_rows()
        if not any(self._wt_is_keep(r, keep) for r in left):
            raise MiroDataError(f"Withholding tax: the {keep} TDS line is missing - invoice not posted")
        others = [r for r in left if not self._wt_is_keep(r, keep) and r["code"]]
        if others:
            raise SapError(f"Withholding tax: other WTax code(s) could not be removed: {others}")
        self._wt_com("back to Basic data tab", lambda: self.select_tab("HEADER_TOTAL"))
        if self.cfg.collapse_header and not self.collapsed:       # same state as before this step
            if self._wt_com("collapse header", lambda: self.s.press_name("RM08M-HEADER_COLLAPSE", required=False)):
                self.collapsed = True

    def leave(self) -> None:
        """Exit MIRO without saving (answers 'Yes, data will be lost')."""
        try:
            self.s.okcode("/n")
            for _ in range(4):
                if not self.s.popup_open():
                    break
                for btn in ("wnd[1]/usr/btnSPOP-OPTION1", "wnd[1]/tbar[0]/btn[0]"):
                    if self.s.exists(btn):
                        self.s.find(btn).Press()
                        self.s.wait_ready()
                        break
                else:
                    self.s.vkey(12, wnd=1)
                time.sleep(self.cfg.poll_interval)
            # still in MIRO (e.g. an error message blocks /n): go BACK like the user does (F3), answer 'data will be lost'
            for _ in range(2):
                if self.s.transaction().upper() != "MIRO":
                    break
                self.s.vkey(3)
                for __ in range(3):
                    if not self.s.popup_open():
                        break
                    if self.s.exists("wnd[1]/usr/btnSPOP-OPTION1"):
                        self.s.find("wnd[1]/usr/btnSPOP-OPTION1").Press()
                        self.s.wait_ready()
                    else:
                        self.s.vkey(12, wnd=1)
        except Exception:
            pass
