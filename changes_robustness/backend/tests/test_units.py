from app.services.textutil import clean_grn, grn_is_valid, is_valid_po, norm_key
from app.services.validate import hsn_agree
from app.models import GstTaxCode
from app.services.gst import pick_tax_code


def test_grn_clean():
    assert clean_grn("50-343863") == "5000343863" and grn_is_valid("5000343863")


def test_po():
    assert is_valid_po("8100007531") and not is_valid_po("123")


def test_dedupe_key():
    assert norm_key(" 428/26-27 ") == norm_key("428/26-27")


def test_hsn_agree():
    assert hsn_agree("8207", "82073000") and not hsn_agree("8207", "7318")


def test_gst_master(db):
    assert db.query(GstTaxCode).count() > 10
    r = pick_tax_code(db, 18.0, 9.0, "CGST_SGST")
    assert r and r.tax_code == "I3"
    r = pick_tax_code(db, 18.0, 18.0, "IGST")
    assert r and r.tax_code == "I8"


# ---- PO series 51/61 rule, GRN date cutoff, exception sub-folders
def test_grn_date_cutoff(monkeypatch):
    from app.services.pipeline import _grn_date_exception
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "grn_cutoff_date", "2026-09-09", raising=False)
    assert _grn_date_exception({"grn_number": "5000", "grn_date": "09.09.2026"}) is None      # the cutoff day itself passes
    assert _grn_date_exception({"grn_number": "5000", "grn_date": "08.09.2026"}) is None
    r = _grn_date_exception({"grn_number": "5000", "grn_date": "10.09.2026"})
    assert r and r[0] == "grn_date_cutoff"
    assert _grn_date_exception({"grn_number": "5000", "grn_date": ""}) is None                 # unknown date never triggers
    monkeypatch.setattr(get_settings(), "grn_cutoff_date", "", raising=False)
    assert _grn_date_exception({"grn_number": "5000", "grn_date": "10.09.2026"}) is None        # rule switched off


def test_exception_subfolders():
    from app.services.workflow import EXCEPTION_SUBFOLDERS
    assert EXCEPTION_SUBFOLDERS["po_series_mismatch"] == "po_series_mismatch"
    assert EXCEPTION_SUBFOLDERS["grn_date_cutoff"] == "grn_date_exception"
