"""A stuck / half-closed SAP logon window (e.g. right after a recovery) must not fail the whole run."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libraries"))
from miro import miro_screen as ms                       # noqa: E402
from miro.sapgui import SapError, SapLogonError           # noqa: E402


class El:
    Text = ""
    def Maximize(self): pass
    def Select(self): pass
    def Visualize(self, *_): pass


class Sess:
    """ids = the elements that exist on this fake screen"""
    def __init__(self, ids, user="ATC01021", program="SAPMSYST"):
        self.ids, self.Info = set(ids), SimpleNamespace(User=user, Program=program, Client="150")
        self.Busy = False
    def FindById(self, i):
        if i in self.ids:
            return El()
        raise KeyError(i)


class Conn:
    def __init__(self, sess, desc="KTFL HANA SANDBOX"):
        self.Description, self.closed = desc, False
        self.Children = SimpleNamespace(Count=1, ElementAt=lambda i: sess)
    def CloseConnection(self):
        self.closed = True


def app_with(conns, opened):
    a = SimpleNamespace()
    a.Children = SimpleNamespace(Count=len(conns), ElementAt=lambda i: conns[i])
    def open_conn(name, flag):
        opened.append(name)
        return Conn(Sess({"wnd[0]", "wnd[0]/usr/txtRSYST-BNAME"}, user="", program="SAPMSYST"), name)
    a.OpenConnection = open_conn
    return a


def cfg():
    return SimpleNamespace(sap_backend="gui", sap_connection="KTFL HANA SANDBOX", sap_client="150", sap_user="ROBOT", sap_password="x",
                           sap_language="EN", sap_multi_logon_option=2, step_delay=0, poll_interval=0.01, wait_timeout=1,
                           sap_response_timeout=1, sap_user_match=True)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(ms.time, "sleep", lambda s: None)
    monkeypatch.setattr(ms, "_wait_logon_screen", lambda s, seconds=12: "" if not (s.exists("wnd[0]/usr/txtRSYST-BNAME") or s.popup_open()) else
                        ("fields" if s.exists("wnd[0]/usr/txtRSYST-BNAME") else "popup"))


def test_stuck_logon_window_is_closed_and_a_new_connection_is_opened(monkeypatch):
    stuck = Conn(Sess({"wnd[0]"}))                         # past the password field, nothing usable on screen (the user's log)
    opened = []
    monkeypatch.setattr(ms, "get_scripting_application", lambda c: app_with([stuck], opened))
    monkeypatch.setattr(ms, "logon", lambda s, c: None) if False else None
    done = []
    real_logon = ms.logon
    def logon_spy(s, c):
        done.append(1)
        if not s.exists("wnd[0]/usr/txtRSYST-BNAME") and not s.popup_open() and len(done) == 1:
            raise SapError("SAP logon screen is not available")
        return None
    monkeypatch.setattr(ms, "logon", logon_spy)
    s = ms.connect_sap(cfg())
    assert stuck.closed is True and opened == ["KTFL HANA SANDBOX"] and s.opened_by_robot is True


def test_wrong_password_is_never_retried(monkeypatch):
    stuck = Conn(Sess({"wnd[0]", "wnd[0]/usr/txtRSYST-BNAME"}))
    opened = []
    monkeypatch.setattr(ms, "get_scripting_application", lambda c: app_with([stuck], opened))
    monkeypatch.setattr(ms, "logon", lambda s, c: (_ for _ in ()).throw(SapLogonError("SAP logon failed: wrong password")))
    with pytest.raises(SapLogonError):
        ms.connect_sap(cfg())
    assert opened == [] and stuck.closed is False          # no second attempt that could lock the user


def test_logon_continues_when_a_dialog_is_open_instead_of_the_password_fields():
    sess = Sess({"wnd[0]", "wnd[1]", "wnd[1]/usr/radMULTI_LOGON_OPT2", "wnd[1]/tbar[0]/btn[0]"})
    s = ms.SapSession(sess, cfg())
    s.say = lambda m: None
    calls = []
    # after the dialog is confirmed the session counts as logged on
    orig = ms._logged_on
    ms._logged_on = lambda x: bool(calls)
    try:
        el = El()
        el.Press = lambda: (calls.append(1), sess.ids.discard("wnd[1]"))
        sess.FindById = lambda i, _f=sess.FindById: el if i == "wnd[1]/tbar[0]/btn[0]" else _f(i)
        ms.logon(s, cfg())
    finally:
        ms._logged_on = orig
    assert calls == [1]                                     # the dialog was confirmed; no "element not found" crash
