"""PO series 83 (subcontract) at the robot: default HSN 998898 and withholding tax 194C only; 51/61 keep 194Q."""
import pytest

from libraries.miro.matching import MiroDataError, is_subcontract, plan_hsn, with_default_hsn
from libraries.miro.miro_screen import MiroScreen


class Row:                                   # what read_rows() returns for a MIRO item row
    def __init__(self, index, po_item, amount, hsn):
        self.index, self.po_item, self.amount, self.hsn = index, po_item, amount, hsn


def test_series_detection():
    assert is_subcontract({"po_number": "8300005349"})
    assert not is_subcontract({"po_number": "5100002351"}) and not is_subcontract({"po_number": "6100019846"})
    assert not is_subcontract({"po_number": "8100007531"}) and not is_subcontract({})


def test_default_hsn_replaces_the_invoice_hsn():
    inv = {"po_number": "8300005349", "hsn_sac": "7318",
           "lines": [{"po_item": "00010", "hsn_sac": "7318", "amount": 100.0}, {"po_item": "00020", "hsn_sac": "8207", "amount": 50.0}]}
    rows = [Row(0, "00010", 100.0, "998898"), Row(1, "00020", 50.0, "73181500")]
    changes, notes = plan_hsn(rows, with_default_hsn(inv, "998898"), 1.0)
    assert changes == {1: "998898"}                       # the row that is not 998898 is edited, the other is left
    assert inv["lines"][0]["hsn_sac"] == "7318"           # the original dict is not modified
    assert any("HSN row 1: 998898 OK" in n for n in notes)


class FakeCell:
    def __init__(self, rows, i): self.rows, self.i = rows, i
    @property
    def Text(self): return self.rows[self.i]["code"] or "__"
    @Text.setter
    def Text(self, v): self.rows[self.i]["code"] = v
    def SetFocus(self): pass
    CaretPosition = 0


class FakeS:
    def __init__(self, rows): self.rows = rows
    def find(self, ident, required=True):
        if "WITHCD" in ident:
            import re
            return FakeCell(self.rows, int(re.search(r",(\d+)\]", ident).group(1)))
        return type("T", (), {"Select": lambda s: None})()
    def wait_ready(self): pass
    def enter(self): pass
    def screen_info(self): return ""
    def press_name(self, *a, **k): return True


def screen(rows):
    m = MiroScreen.__new__(MiroScreen)
    m.s, m.log, m.collapsed = FakeS(rows), [], False
    class C: collapse_header = False
    m.cfg = C()
    m.expand_header = lambda: None
    m.select_tab = lambda t: None
    m.handle_messages = lambda w: None
    m._wt_rows = lambda: [dict(r) for r in rows]
    m._wt_com = lambda label, fn: fn()
    return m


def lines():
    return [{"row": 0, "name": "194Q- TDS on Purchase of Goods", "code": "J0"},
            {"row": 1, "name": "194C- TDS on Contractors", "code": "C1"},
            {"row": 2, "name": "194J- TDS on Fees", "code": "J1"}]


def test_194c_only_for_subcontract():
    rows = lines()
    screen(rows).handle_withholding_tax("194C")
    left = {r["name"][:4]: r["code"] for r in rows}
    assert left == {"194Q": "", "194C": "C1", "194J": ""}      # only 194C keeps its code


def test_194q_stays_the_rule_for_material():
    rows = lines()
    screen(rows).handle_withholding_tax()                      # default = 194Q (unchanged behaviour)
    left = {r["name"][:4]: r["code"] for r in rows}
    assert left == {"194Q": "J0", "194C": "", "194J": ""}


def test_missing_194c_is_a_data_error():
    rows = [{"row": 0, "name": "194Q- TDS on Purchase of Goods", "code": "J0"}]
    with pytest.raises(MiroDataError, match="194C"):
        screen(rows).handle_withholding_tax("194C")
