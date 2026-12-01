"""post(): popup text is captured, the document number is read from a popup, error popups raise."""
import pytest
from libraries.miro.miro_screen import MiroScreen


class FakeS:
    def __init__(self, popups, status):
        self.popups, self._status, self.keys = list(popups), status, []
    def vkey(self, k, wnd=0):
        self.keys.append(k)
        if wnd == 1 and self.popups: self.popups.pop(0)
    def popup_open(self): return bool(self.popups)
    def popup_text(self): return self.popups[0]
    def enter(self, w=0): self.popups.pop(0)
    def status(self): return self._status


def make(popups, status):
    m = MiroScreen.__new__(MiroScreen)
    m.s, m.log = FakeS(popups, status), []
    class C: stop_on_duplicate_warning = True
    m.cfg = C()
    return m


def test_doc_from_popup():
    m = make(["Information  Document 5105600123 was posted"], ("", ""))
    doc, _ = m.post()
    assert doc == "5105600123"


def test_doc_from_status():
    m = make([], ("S", "Document no. 5105600124 created"))
    assert m.post()[0] == "5105600124"


def test_no_doc_reports_popup_text():
    m = make(["Some confirmation"], ("", ""))
    doc, detail = m.post()
    assert doc == "" and "Some confirmation" in detail
    assert any("popup" in x for x in m.log)


def test_error_status_raises():
    m = make([], ("E", "Posting not possible"))
    with pytest.raises(Exception):
        m.post()


def test_wrong_doc_type_popup_changes_type_and_posts_again():
    from libraries.miro.matching import wrong_doc_type
    assert wrong_doc_type("Cancel | Doc Type Is Incorrect Please Maintain as X0") == "X0"
    m = make(["Cancel | Doc Type Is Incorrect Please Maintain as X0"], ("S", "Document no. 5105600999 created"))
    applied = []
    m._apply_sap_doc_type = lambda k, t: applied.append(k)
    doc, _ = m.post()
    assert applied == ["X0"] and doc == "5105600999" and 12 in m.s.keys


def test_wrong_doc_type_twice_is_review():
    from libraries.miro.matching import MiroDataError
    class S2(FakeS):
        def popup_text(self): return "Doc Type Is Incorrect Please Maintain as X0"
        def enter(self, w=0): pass
        def vkey(self, k, wnd=0): self.keys.append(k)
    m = make([], ("", ""))
    m.s = S2(["x"], ("", ""))
    m._apply_sap_doc_type = lambda k, t: None
    with pytest.raises(MiroDataError, match="still incorrect"):
        m.post()


def test_doc_typ_spelling_from_real_sap():
    from libraries.miro.matching import wrong_doc_type
    assert wrong_doc_type("Cancel | Doc Typ Is Incorrect Please Maintain as X3") == "X3"
    assert wrong_doc_type("Cancel | Doc Typ Is Incorrect Please Maintain as X1") == "X1"


def test_balance_zero_still_sets_doc_type():
    import inspect
    from libraries.MiroLibrary import MiroLibrary
    src = inspect.getsource(MiroLibrary.amount_and_balance)
    assert "fill_details" in src


def test_journal_entry_number_captured():
    from libraries.miro.matching import extract_journal_number as j
    assert j("Invoice document 5100205724 was posted (Journal Entry: 2728005645)") == "2728005645"
    assert j("Document 5100205724 posted") == ""
    m = make(["Invoice document 5100205724 was posted (Journal Entry: 2728005645)"], ("", ""))
    doc, txt = m.post()
    assert doc == "5100205724" and j(txt) == "2728005645"
