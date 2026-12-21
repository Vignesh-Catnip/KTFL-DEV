"""
Thin, defensive wrapper around SAP GUI Scripting (the same API your .vbs recording uses).

Why SAP GUI Scripting and not keyboard/Tab automation (IBM RPA flow):
  * fields are addressed by their technical name (INVFO-BLDAT, RM08M-EBELN ...), not by Tab counts
  * the MIRO item table can be read cell by cell, so lines are chosen by GRN, not by position
  * status-bar messages (errors / warnings / document number) can be read reliably

Prerequisites on the robot PC / SAP server:
  * SAP GUI option  "Enable scripting"  ON, and "Notify when a script attaches" OFF
  * server parameter  sapgui/user_scripting = TRUE  (Basis) for the robot user
  * pywin32 installed (pip install pywin32)
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

from .config import Config


class SapError(Exception):
    """SAP showed an error message or did not reach the expected screen."""
    ROBOT_SUPPRESS_NAME = True


class SapLogonError(SapError):
    """SAP refused the logon (wrong / expired password, locked user). Never retried - a retry could lock the user."""


class SapTimeoutError(SapError):
    """SAP did not answer in time (busy / frozen). The session must be closed and reopened - never reused."""


FIELD_TYPES = ("GuiCTextField", "GuiTextField", "GuiComboBox", "GuiPasswordField", "GuiCheckBox",
               "GuiRadioButton", "GuiButton", "GuiTableControl", "GuiLabel")


def _find_logon_exe(cfg: Config):
    """SAP_LOGON_EXE, or the same file under 'Program Files (x86)' (32-bit SAP GUI)."""
    cands = [cfg.sap_logon_exe, cfg.sap_logon_exe.replace("Program Files\\", "Program Files (x86)\\", 1),
             r"C:\Program Files (x86)\SAP\FrontEnd\SAPgui\saplogon.exe", r"C:\Program Files\SAP\FrontEnd\SAPgui\saplogon.exe"]
    for c in cands:
        if c and Path(c).exists():
            return c
    return None


def get_scripting_application(cfg: Config):
    """Return the SAP GUI scripting engine (starts SAP Logon if needed)."""
    if cfg.sap_backend == "fake":
        from .fake_sap import FakeSapApplication
        return FakeSapApplication.from_scenario(cfg.fake_scenario)

    import pythoncom  # noqa: F401  (pywin32)
    import win32com.client

    def _engine():
        eng = win32com.client.GetObject("SAPGUI").GetScriptingEngine
        _ = eng.Children.Count            # a stale object left over from a killed SAP raises here -> SAP is started again
        return eng

    try:
        return _engine()
    except Exception:
        exe = _find_logon_exe(cfg)
        if exe is None:
            raise SapError(f"SAP Logon not running and not found at {cfg.sap_logon_exe} (set SAP_LOGON_EXE)")
        subprocess.Popen([exe])
        deadline = time.time() + 60
        while time.time() < deadline:
            time.sleep(2)
            try:
                return _engine()
            except Exception:
                continue
        raise SapError("SAP Logon started but scripting engine not available - is scripting enabled?")


class SapSession:
    def __init__(self, session, cfg: Config):
        self.s = session
        self.cfg = cfg
        self.say = print                     # replaced by the Robot library (console + log)

    # ------------------------------------------------------------ watch mode
    def _show(self, el, text: str) -> None:
        """Print what the robot does; with MIRO_STEP_DELAY > 0 also draw a red frame
        around the field in SAP and pause, so a person can follow every step."""
        self.say(f"  > {text}")
        if self.cfg.step_delay > 0:
            if el is not None:
                try:
                    el.Visualize(True)
                except Exception:
                    pass
            time.sleep(self.cfg.step_delay)
            if el is not None:
                try:
                    el.Visualize(False)
                except Exception:
                    pass

    # ------------------------------------------------------------ element access
    def find(self, element_id: str, required: bool = True):
        try:
            return self.s.FindById(element_id)
        except Exception:
            if required:
                raise SapError(f"SAP element not found: {element_id}")
            return None

    def exists(self, element_id: str) -> bool:
        return self.find(element_id, required=False) is not None

    def find_name(self, name: str, types=FIELD_TYPES, container: str = "wnd[0]/usr", required: bool = True):
        """Find a control by technical name anywhere inside a container, independent of the
        subscreen number (MIRO switches 6005 <-> 6006 when the header is collapsed)."""
        cont = self.find(container, required=required)
        if cont is not None:
            for t in types:
                try:
                    el = cont.FindByName(name, t)
                    if el is not None:
                        return el
                except Exception:
                    continue
        if required:
            raise SapError(f"Field '{name}' not found on screen {self.screen_info()}")
        return None

    def set_field(self, name: str, value: str, container: str = "wnd[0]/usr") -> None:
        el = self.find_name(name, container=container)
        t = getattr(el, "Type", "")
        self._show(el, f"Type {name} = {value}")
        if t == "GuiComboBox":
            el.Key = str(value)
        elif t == "GuiCheckBox":
            el.Selected = bool(value)
        else:
            el.Text = str(value)
            try:
                el.SetFocus()
                el.CaretPosition = len(str(value))
            except Exception:
                pass

    def get_text(self, name: str, container: str = "wnd[0]/usr", required: bool = True) -> str:
        el = self.find_name(name, container=container, required=required)
        return "" if el is None else str(el.Text or "")

    def press_name(self, name: str, container: str = "wnd[0]/usr", required: bool = True) -> bool:
        el = self.find_name(name, types=("GuiButton",), container=container, required=required)
        if el is None:
            return False
        self._show(el, f"Press button {name}")
        el.Press()
        self.wait_ready()
        return True

    # ------------------------------------------------------------ keys / transactions
    def enter(self, wnd: int = 0) -> None:
        self._show(None, "Press Enter" + (" (popup)" if wnd else ""))
        self.find(f"wnd[{wnd}]").SendVKey(0)
        self.wait_ready()

    def vkey(self, key: int, wnd: int = 0) -> None:
        names = {11: "Save (Ctrl+S)", 12: "Cancel (F12)", 3: "Back (F3)"}
        self._show(None, f"Press {names.get(key, f'key {key}')}" + (" (popup)" if wnd else ""))
        self.find(f"wnd[{wnd}]").SendVKey(key)
        self.wait_ready()

    def okcode(self, code: str) -> None:
        el = self.find("wnd[0]/tbar[0]/okcd")
        self._show(el, f"Command field: {code}")
        el.Text = code
        self.enter()

    def wait_ready(self) -> None:
        """Wait until SAP is not busy. No answer within the response timeout (default 15 s) = SapTimeoutError.
        While saving (post / park) the longer save timeout applies - see long_wait()."""
        limit = getattr(self, "_wait_limit", None) or getattr(self.cfg, "sap_response_timeout", 15.0)
        deadline = time.time() + limit
        while time.time() < deadline:
            try:
                if not self.s.Busy:
                    return
            except Exception:
                return
            time.sleep(self.cfg.poll_interval)
        raise SapTimeoutError(f"SAP timeout - no response after {limit:g}s (session busy / not responding)")

    def long_wait(self, seconds: float):
        """with sap.long_wait(30): ...  - a longer limit for the save itself (SAP may legitimately need longer)."""
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            old = getattr(self, "_wait_limit", None)
            self._wait_limit = seconds
            try:
                yield
            finally:
                self._wait_limit = old
        return _cm()

    def is_responding(self) -> bool:
        """True when SAP answers a trivial question within the response timeout."""
        try:
            self.wait_ready()
            _ = self.s.Info.SystemName
            return True
        except Exception:
            return False

    # ------------------------------------------------------------ status bar / popups
    def status(self) -> tuple[str, str]:
        sb = self.find("wnd[0]/sbar", required=False)
        if sb is None:
            return "", ""
        return str(sb.MessageType or ""), str(sb.Text or "")

    def popup_open(self) -> bool:
        return self.exists("wnd[1]")

    def popup_text(self) -> str:
        """All visible text of the popup (title + labels) for logging."""
        w = self.find("wnd[1]", required=False)
        if w is None:
            return ""
        parts = [str(getattr(w, "Text", "") or "")]
        usr = self.find("wnd[1]/usr", required=False)
        if usr is not None:
            try:
                for i in range(usr.Children.Count):
                    t = str(getattr(usr.Children.ElementAt(i), "Text", "") or "").strip()
                    if t:
                        parts.append(t)
            except Exception:
                pass
        return " | ".join(p for p in parts if p)

    def screen_info(self) -> str:
        try:
            i = self.s.Info
            return f"{i.Transaction}/{i.Program}/{i.ScreenNumber}"
        except Exception:
            return "?"

    def transaction(self) -> str:
        try:
            return str(self.s.Info.Transaction or "")
        except Exception:
            return ""

    def screenshot(self, path: Path) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.find("wnd[0]").HardCopy(str(path), "PNG")
            return str(path)
        except Exception:
            return ""

    def select_menu(self, *labels: str) -> None:
        """Walk the menu bar by visible text, e.g. select_menu('Invoice document', 'Park')."""
        node = self.find("wnd[0]/mbar")
        for label in labels:
            want = label.lower().replace("&", "")
            hit = None
            for i in range(node.Children.Count):
                child = node.Children.ElementAt(i)
                if str(child.Text).lower().replace("&", "").strip() == want:
                    hit = child
                    break
            if hit is None:
                raise SapError(f"Menu entry '{label}' not found")
            node = hit
        node.Select()
        self.wait_ready()


def dismiss_crash_dialogs() -> int:
    """SAP GUI crashed: Windows shows 'Sapfewdbg Exception ... Press OK to prepare an email' and the GUI stays frozen until
    it is closed. Close that dialog (WM_CLOSE - NOT OK, which would open an e-mail). Only these crash windows are touched.
    Returns how many were closed (always 0 outside Windows)."""
    import os
    if os.name != "nt":
        return 0
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        found: list = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                n = user32.GetWindowTextLengthW(hwnd)
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if buf.value.lower().startswith("sapfewdbg"):
                    found.append(hwnd)
            return True

        user32.EnumWindows(_cb, 0)
        for h in found:
            user32.PostMessageW(h, 0x0010, 0, 0)          # WM_CLOSE
        return len(found)
    except Exception:
        return 0


# ----------------------------------------------------------------------------- "SAP Logon (Not Responding)"
SAP_PROCESSES = ("saplogon.exe", "sapgui.exe", "saplgpad.exe")


def sap_not_responding() -> bool:
    """True when Windows shows SAP Logon / SAP GUI as 'Not Responding' (the window title says so too).
    Closing a connection through the frozen SAP Logon does not help - only ending the processes does."""
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "STATUS eq NOT RESPONDING", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=20).stdout.lower()
        return any(p in out for p in ("saplogon.exe", "sapgui.exe"))
    except Exception:
        return False


def kill_sap(wait: float = 20.0) -> bool:
    """End SAP Logon and every SAP GUI window (what a person does by hand: close SAP completely).
    Returns True when no SAP process is left. Windows only."""
    if os.name != "nt":
        return True
    dismiss_crash_dialogs()
    for p in SAP_PROCESSES:
        try:
            subprocess.run(["taskkill", "/F", "/T", "/IM", p], capture_output=True, timeout=30)
        except Exception:
            pass
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=20).stdout.lower()
        except Exception:
            return True
        if not any(p in out for p in SAP_PROCESSES):
            return True
        time.sleep(1)
    return False


class SapWatchdog(threading.Thread):
    """Runs next to the robot. When SAP Logon / SAP GUI stays 'Not Responding' for `limit` seconds it is ended.
    A robot call stuck inside the frozen SAP then fails at once (instead of hanging for ever) and the normal recovery
    (start SAP again, log on, check, continue) takes over. Uses only tasklist/taskkill - no SAP COM calls."""

    def __init__(self, limit: float = 30.0, poll: float = 3.0, on_kill=None):
        super().__init__(daemon=True, name="sap-watchdog")
        self.limit, self.poll, self.on_kill = limit, poll, on_kill
        self.kills = 0
        self._stop_evt = threading.Event()

    def stop(self) -> None:
        self._stop_evt.set()

    def run(self) -> None:
        since = None
        while not self._stop_evt.wait(self.poll):
            if sap_not_responding():
                since = since or time.time()
                if time.time() - since >= self.limit:
                    self.kills += 1
                    kill_sap()
                    if self.on_kill:
                        try:
                            self.on_kill()
                        except Exception:
                            pass
                    since = None
            else:
                since = None
