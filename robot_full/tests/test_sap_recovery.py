"""SAP stops answering: 15 s timeout -> close, reopen, verify -> retry only when safe; unrecoverable -> stop."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libraries"))
pytest.importorskip("robot")
import MiroLibrary as ml                                   # noqa: E402
from miro.sapgui import SapError, SapSession, SapTimeoutError   # noqa: E402


class BusySession:
    Busy = True
    class Info:
        SystemName = "PRD"


def cfg(**k):
    base = dict(sap_response_timeout=0.3, save_wait_timeout=1.0, poll_interval=0.05, wait_timeout=30.0, retry_on_failure=1,
                mode="POST", max_attempts=3)
    base.update(k)
    return SimpleNamespace(**base)


def session(busy=True):
    s = SapSession.__new__(SapSession)
    s.s, s.cfg = BusySession() if busy else SimpleNamespace(Busy=False, Info=SimpleNamespace(SystemName="PRD")), cfg()
    return s


def test_busy_sap_times_out_with_the_response_timeout():
    with pytest.raises(SapTimeoutError, match="timeout"):
        session().wait_ready()


def test_save_gets_the_longer_limit():
    s = session()
    import time
    t0 = time.time()
    with pytest.raises(SapTimeoutError):
        with s.long_wait(0.8):
            s.wait_ready()
    assert 0.7 < time.time() - t0 < 2
    t0 = time.time()
    with pytest.raises(SapTimeoutError):
        s.wait_ready()                                     # back to the short limit afterwards
    assert time.time() - t0 < 0.7


def test_is_responding():
    assert session(busy=False).is_responding() is True
    assert session(busy=True).is_responding() is False


class Db:
    def __init__(self, status="IN_PROGRESS"):
        self.status = status

    def current_status(self, _):
        return self.status


def lib(sap_ok=True, db_status="IN_PROGRESS", recover_result=True):
    L = ml.MiroLibrary()
    L.cfg, L.db = cfg(), Db(db_status)
    L.sap = SimpleNamespace(is_responding=lambda: sap_ok)
    L.miro = object()
    L._error_kind, L._sap_timeout = "SAP", True
    L.calls = []
    L.recover_sap = lambda reason="": (L.calls.append(reason), recover_result)[1]
    return L


INV = {"id": 5, "invoice_number": "X1"}


def test_timeout_then_recovery_then_retry_once():
    L = lib()
    assert L.should_retry(INV, "SAP timeout - no response after 15s") is True
    assert len(L.calls) == 1                               # SAP was closed / reopened before the retry


def test_timeout_but_sap_cannot_be_reopened_no_retry():
    assert lib(recover_result=False).should_retry(INV, "SAP timeout") is False


def test_timeout_and_invoice_state_changed_meanwhile_no_retry():
    for st in ("POSTED", "UNKNOWN", "FAILED", ""):
        assert lib(db_status=st).should_retry(INV, "SAP timeout") is False, st


def test_timeout_while_saving_is_unknown_and_never_retried():
    L = lib()
    L._error_kind = "SAVE"                                 # set by Complete Invoice when SAP went silent during the save
    assert L.should_retry(INV, "SAP timeout") is False and L.calls == []


def test_data_errors_are_not_retried_and_do_not_touch_sap():
    L = lib(sap_ok=True)
    L._error_kind, L._sap_timeout = "DATA", False
    assert L.should_retry(INV, "HSN mismatch") is False and L.calls == []


def test_ensure_sap_responding_recovers_after_a_timeout_and_reports_failure():
    assert lib(recover_result=True).ensure_sap_responding("SAP timeout") is True
    assert lib(recover_result=False).ensure_sap_responding("SAP timeout") is False
    L = lib(sap_ok=True)
    L._sap_timeout = False
    assert L.ensure_sap_responding("some data error") is True and L.calls == []        # healthy SAP: nothing is closed


def test_recover_sap_closes_reopens_and_verifies(monkeypatch):
    L = ml.MiroLibrary()
    L.cfg = cfg()
    L._run_stats = {}
    closed, opened = [], []
    new = SimpleNamespace(is_responding=lambda: True, screen_info=lambda: "ok")
    monkeypatch.setattr("miro.miro_screen.close_sap", lambda s: closed.append(s), raising=False)
    monkeypatch.setattr(ml, "connect_sap", lambda c: (opened.append(1), new)[1])
    monkeypatch.setattr(ml, "MiroScreen", lambda s, c: "screen")
    L.sap = "old"
    assert L.recover_sap("test") is True
    assert closed == ["old"] and opened == [1] and L.sap is new and L.miro == "screen" and L._run_stats["SAP_RECOVERED"] == 1


def test_recover_sap_gives_up_after_two_attempts(monkeypatch):
    L = ml.MiroLibrary()
    L.cfg, L._run_stats, L.sap = cfg(), {}, "old"
    monkeypatch.setattr("miro.miro_screen.close_sap", lambda s: None, raising=False)
    monkeypatch.setattr(ml, "connect_sap", lambda c: (_ for _ in ()).throw(SapError("SAP Logon not running")))
    monkeypatch.setattr(ml.time, "sleep", lambda s: None)
    assert L.recover_sap("test") is False and L.sap is None and L.miro is None


class com_error(Exception):                                # same class name as pywintypes.com_error
    pass


def test_raw_com_error_is_turned_into_a_message_that_names_the_step():
    L = lib()
    L.miro = SimpleNamespace(log=["[basic] date set", "[po] PO entered", "[grn] row 3 ticked", "[hsn] HSN 7326 checked"])

    @ml._track
    def check_hsn(self, invoice):
        raise com_error(-2147352567, "Exception occurred.", (613, "SAP Frontend Server", "The method got an invalid argument.", None, 0, 0), None)
    with pytest.raises(SapError) as e:
        check_hsn(L, INV)
    msg = str(e.value)
    assert "Step 'check hsn'" in msg and "invalid argument" in msg and "HSN 7326 checked" in msg
    assert L._error_kind == "SAP"                           # a SAP-side rejection: handled like other SAP errors


def test_already_entered_error_is_a_data_error_not_retried():
    from miro.matching import MiroDataError
    from miro.miro_screen import MiroScreen
    s = SimpleNamespace(popup_open=lambda: False, status=lambda: ("E", "Check if invoice already entered under journal entry 2729005026 2027"))
    m = MiroScreen(s, SimpleNamespace(stop_on_duplicate_warning=True))
    with pytest.raises(MiroDataError, match="2729005026 2027"):
        m.handle_messages("tax code")
    L = lib()
    L._error_kind, L._sap_timeout = "DATA", False
    assert L.should_retry(INV, "SAP duplicate-invoice: Check if invoice already entered") is False and L.calls == []


def test_crash_dialog_helper_is_harmless_without_windows():
    from miro.sapgui import dismiss_crash_dialogs
    assert dismiss_crash_dialogs() == 0


def test_crash_dialog_forces_recovery(monkeypatch):
    L = lib(sap_ok=True)
    L._sap_timeout = False
    monkeypatch.setattr(ml, "dismiss_crash_dialogs", lambda: 1)
    assert L.ensure_sap_responding("some error") is True and len(L.calls) == 1


# ---------------------------------------------------------------------------- "SAP Logon (Not Responding)"
def test_watchdog_ends_sap_only_after_it_stayed_not_responding(monkeypatch):
    from miro import sapgui
    import time as t
    state = {"nr": True, "kills": 0}
    monkeypatch.setattr(sapgui, "sap_not_responding", lambda: state["nr"])
    monkeypatch.setattr(sapgui, "kill_sap", lambda wait=20: state.__setitem__("kills", state["kills"] + 1) or True)
    fired = []
    wd = sapgui.SapWatchdog(limit=0.25, poll=0.03, on_kill=lambda: fired.append(1))
    wd.start()
    t.sleep(0.12)
    state["nr"] = False                                  # SAP recovered by itself before the limit: nothing is killed
    t.sleep(0.4)
    assert state["kills"] == 0
    state["nr"] = True
    t.sleep(0.6)
    wd.stop()
    assert state["kills"] >= 1 and fired


def test_recovery_ends_sap_completely_when_sap_logon_is_not_responding(monkeypatch):
    L = ml.MiroLibrary()
    L.cfg = cfg(sap_hard_restart=True, sap_backend="gui")
    L._run_stats, L.sap = {}, "old"
    calls = []
    new = SimpleNamespace(is_responding=lambda: True, screen_info=lambda: "ok")
    monkeypatch.setattr("miro.miro_screen.close_sap", lambda s: calls.append("close"), raising=False)
    monkeypatch.setattr(ml, "sap_not_responding", lambda: True)
    monkeypatch.setattr(ml, "kill_sap", lambda: calls.append("KILL") or True)
    monkeypatch.setattr(ml, "connect_sap", lambda c: (calls.append("connect"), new)[1])
    monkeypatch.setattr(ml, "MiroScreen", lambda s, c: "screen")
    monkeypatch.setattr(ml.MiroLibrary, "_start_watchdog", lambda self: None)
    monkeypatch.setattr(ml.time, "sleep", lambda s: None)
    assert L.recover_sap("SAP Logon (Not Responding)") is True
    assert calls == ["close", "KILL", "connect"]          # killed BEFORE trying to open a new connection


def test_second_recovery_attempt_always_ends_sap_completely(monkeypatch):
    L = ml.MiroLibrary()
    L.cfg = cfg(sap_hard_restart=True, sap_backend="gui")
    L._run_stats, L.sap = {}, "old"
    calls = []
    sessions = [SimpleNamespace(is_responding=lambda: False, screen_info=lambda: ""),
                SimpleNamespace(is_responding=lambda: True, screen_info=lambda: "ok")]
    monkeypatch.setattr("miro.miro_screen.close_sap", lambda s: None, raising=False)
    monkeypatch.setattr(ml, "sap_not_responding", lambda: False)
    monkeypatch.setattr(ml, "kill_sap", lambda: calls.append("KILL") or True)
    monkeypatch.setattr(ml, "connect_sap", lambda c: sessions.pop(0))
    monkeypatch.setattr(ml, "MiroScreen", lambda s, c: "screen")
    monkeypatch.setattr(ml.MiroLibrary, "_start_watchdog", lambda self: None)
    monkeypatch.setattr(ml.time, "sleep", lambda s: None)
    assert L.recover_sap("x") is True and calls == ["KILL"]


def test_hard_restart_can_be_switched_off(monkeypatch):
    L = ml.MiroLibrary()
    L.cfg = cfg(sap_hard_restart=False, sap_backend="gui")
    L._run_stats, L.sap = {}, None
    monkeypatch.setattr(ml, "kill_sap", lambda: (_ for _ in ()).throw(AssertionError("must not kill")))
    monkeypatch.setattr(ml, "sap_not_responding", lambda: True)
    monkeypatch.setattr(ml, "connect_sap", lambda c: (_ for _ in ()).throw(SapError("no")))
    monkeypatch.setattr(ml.time, "sleep", lambda s: None)
    assert L.recover_sap("x") is False


def test_helpers_are_harmless_outside_windows():
    from miro import sapgui
    assert sapgui.sap_not_responding() is False and sapgui.kill_sap() is True
