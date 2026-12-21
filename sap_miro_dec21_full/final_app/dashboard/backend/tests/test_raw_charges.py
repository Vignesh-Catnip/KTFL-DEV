"""Raw material invoice charges: freight = qty x 3, loading & packing = qty x 1, insurance = qty x 0.2 (Global Aluminium samples)."""
from app.services.normalize import normalize
from app.services.rawcharges import apply_raw_charges, check_raw_charges, charges_total
from app.services.validate import validate


def _global_1(**kw):
    """Global Aluminium GB26Y-03682: 20,110 KG, material 82,89,643.65, taxable 83,74,105.65, IGST 18 %, total 98,81,445."""
    d = {"vendor": "GLOBAL ALUMINIUM PRIVATE LIMITED", "gstin": "36AAACG7398C1ZI", "invoice_number": "GB26Y-03682",
         "invoice_date": "18-AUG-2026", "po_number_raw": "5100002286", "subtotal": 8374105.65, "cgst": 0, "sgst": 0,
         "igst": 1507339.02, "round_off": 0.33, "total": 9881445.00,
         "freight_charge": 60330.0, "loading_packing_charge": 20110.0, "insurance_charge": 4022.0,
         "lines": [{"item": "Aluminium Bars & Rods 1140", "quantity": 20110.0, "uom": "KG", "rate": 412.22,
                    "hsn_sac": "76042930", "amount": 8289643.65}]}
    d.update(kw)
    return d


def test_freight_qty_x3_and_loading_packing_is_packing_plus_insurance():
    h, lines = normalize(_global_1(), "g1.pdf")                  # packing 20,110.00 + insurance 4,022.00 printed in one cell
    assert h["freight_charge"] == 60330.0 == 20110 * 3
    assert h["loading_packing_charge"] == 24132.0 == 20110 * 1.2       # 20,110 + 4,022 ADDED, not 20,110 alone
    assert h["insurance_charge"] == 0.0
    assert any("added together" in n for n in h["evidence_notes"])
    assert check_raw_charges(h, lines) == []


def test_only_one_of_packing_or_insurance_read_is_reported():
    h, lines = normalize(_global_1(loading_packing_charge=4022.0, insurance_charge=0.0, subtotal=8353995.65), "g1.pdf")
    assert [m["code"] for m in check_raw_charges(h, lines)] == ["LOADING_PACKING_MISMATCH"]        # 4,022 is not qty x 1.2
    h, lines = normalize(_global_1(loading_packing_charge=20110.0, insurance_charge=0.0, subtotal=8370049.65), "g1.pdf")
    assert [m["code"] for m in check_raw_charges(h, lines)] == ["LOADING_PACKING_MISMATCH"]        # 20,110 alone is not enough


def test_line_amount_variants_with_and_without_the_charges():
    from app.services.rawcharges import amount_variants
    h, lines = normalize(_global_1(), "g1.pdf")                  # line = Material Amount
    assert lines[0]["amount"] == 8289643.65
    assert amount_variants(h, lines) == [[8374105.65]]           # + 84,462 (freight 60,330 + loading & packing 24,132)
    d = _global_1()
    d["lines"][0]["amount"] = 8374105.65                         # line = the whole row "Amount"
    h, lines = normalize(d, "g1.pdf")
    assert amount_variants(h, lines) == [[8289643.65]]


def test_three_rows_charges_are_added_up():
    d = _global_1(subtotal=7258113.46, igst=1306460.42, total=8564574.0, freight_charge=52290.0,
                  loading_packing_charge=17430.0, insurance_charge=3486.0)
    d["lines"] = [{"item": "Aluminium Bars & Rods 1140", "quantity": q, "uom": "KG", "rate": 412.22, "amount": a}
                  for q, a in ((3677, 1531157.96), (8466, 3525369.39), (5287, 2201586.11))]
    h, lines = normalize(d, "g2.pdf")
    assert h["loading_packing_charge"] == 20916.0 == 17430 * 1.2 and h["freight_charge"] == 52290.0
    assert check_raw_charges(h, lines) == []


def test_wrong_freight_is_reported_with_the_rule():
    h, lines = normalize(_global_1(freight_charge=50000.0, subtotal=8363775.65), "g1.pdf")
    codes = [m["code"] for m in check_raw_charges(h, lines)]
    assert "FREIGHT_RATE_MISMATCH" in codes
    msg = [m for m in check_raw_charges(h, lines) if m["code"] == "FREIGHT_RATE_MISMATCH"][0]["message"]
    assert "20110" in msg and "60,330.00" in msg


def test_charges_not_read_are_derived_when_the_rates_explain_them():
    d = _global_1(freight_charge=0, loading_packing_charge=0, insurance_charge=0)
    h, lines = normalize(d, "g1.pdf")
    assert (h["freight_charge"], h["loading_packing_charge"], h["insurance_charge"]) == (60330.0, 24132.0, 0.0)
    assert any("not read from the invoice" in n for n in h["evidence_notes"])


def test_invoice_without_charges_is_untouched():
    d = _global_1(freight_charge=0, loading_packing_charge=0, insurance_charge=0, subtotal=8289643.65,
                  igst=1492135.86, total=9781779.51)
    h, lines = normalize(d, "x.pdf")
    assert charges_total(h) == 0
    assert lines[0]["amount"] == 8289643.65
    assert check_raw_charges(h, lines) == []


def test_sunflag_zero_charges_stay_zero():
    d = {"subtotal": 3440026.5, "cgst": 309602.39, "sgst": 309602.39, "total": 4059232.0, "freight_charge": 0.0,
         "loading_packing_charge": 0.0, "insurance_charge": 0.0,
         "lines": [{"item": "CS_RND_85 BM_SAE1040", "quantity": 53.21, "uom": "MT", "rate": 64650.0, "amount": 3440026.5}]}
    h, lines = normalize(d, "s.pdf")
    assert charges_total(h) == 0 and lines[0]["amount"] == 3440026.5


def test_validate_compares_the_taxable_value_with_the_goods_receipt():
    d = _global_1()
    d["lines"][0]["amount"] = 8374105.65
    h, lines = normalize(d, "g1.pdf")
    h.update({"po_number": "5100002266", "grn_number": "5000355461", "sap_checked": True, "grn_amount": 8374206.20})
    r = validate(h, lines)
    codes = [i["code"] for i in r["issues"]]
    assert "GRN_VALUE_MISMATCH" not in codes and "TOTAL_MISMATCH" not in codes


def test_hindalco_total_row_is_not_an_item_and_total_is_not_the_taxable_value():
    d = {"subtotal": 9454675.65, "igst": 1442238.60, "total": 10896914.25,
         "lines": [{"item": "1. AR162-ST-Hard Alloy-Rod", "quantity": 7456.4, "uom": "KG", "rate": 517.5, "amount": 3859134.38},
                   {"item": "2. AR016-ST-Hard Alloy-Rod", "quantity": 8009.3, "uom": "KG", "rate": 518.57, "amount": 4153302.61},
                   {"item": "Whether the tax is payable on reverse charge", "quantity": 15465.7, "uom": "KG", "rate": 518.1, "amount": 8012436.99}]}
    h, lines = normalize(d, "h.pdf")
    assert len(lines) == 2
    assert h["subtotal"] == 8012436.99 and h["total"] == 9454675.65
    assert any("Taxable value" in n for n in h["evidence_notes"])


def test_normal_invoice_is_not_repaired():
    d = {"subtotal": 8012436.99, "igst": 1442238.66, "total": 9454675.65,
         "lines": [{"item": "A", "quantity": 7456.4, "uom": "KG", "rate": 517.5, "amount": 3859134.38},
                   {"item": "B", "quantity": 8009.3, "uom": "KG", "rate": 518.57, "amount": 4153302.61}]}
    h, lines = normalize(d, "n.pdf")
    assert len(lines) == 2 and h["subtotal"] == 8012436.99 and h["total"] == 9454675.65


def test_global_al_2_absurd_totals_are_rebuilt_from_the_lines():
    d = _global_1(subtotal=17430000.0, igst=1743000.0, total=19173000.0, freight_charge=0, loading_packing_charge=0, insurance_charge=0)
    d["lines"] = [{"item": "Aluminium Bars & Rods", "quantity": q, "uom": "KG", "rate": 412.22, "amount": a}
                  for q, a in ((3677, 1515714.56), (846.5, 3489812.19), (5287, 2179380.71))]
    h, lines = normalize(d, "g2.pdf")
    assert [l["quantity"] for l in lines] == [3677.0, 8466.0, 5287.0]
    assert h["freight_charge"] == 52290.0 and h["loading_packing_charge"] == 20916.0
    assert h["subtotal"] == 7258113.46 and h["igst"] == 1306460.42 and h["total"] == 8564574.0
    assert any("rebuilt from the lines" in n for n in h["evidence_notes"])
