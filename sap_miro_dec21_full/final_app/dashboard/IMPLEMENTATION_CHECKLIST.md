# KTFL SAP MIRO process - implementation checklist (Dec 2026)

## 1. Processing order (all 4 invoice types)
1. Extract the invoice (vision model).  2. Read the PO's document type (EKKO.BSART) - it decides the invoice type via `data/po_doc_types.json` (`type`): ZRDO/ZRMO/ZDOM/ZCAP = Material (plant 2002 = Raw Material), ZSCD/ZSCN/ZSCO/ZSUB/ZTRF = Subcontract, ZSER/ZCAS = Service. Whatever the PO number is. PO series (83 / 71,81,82) is only the fallback when BSART cannot be read.  3. PO / GRN / references (never generated: only read from the invoice or retrieved from SQL by GRN /
invoice no / line items).  4. **Currency = INR** (else exception).  5. SQL (EKKO, EKPO, EKBE only).  6. **EKKO.BSART** against the confirmed
document type list.  7. PO / line validation.  8. **EKBE LFBNR / BWART 102 rule**.  9. MIRO only when everything passed.

| # | Requirement | Where | Status |
|---|---|---|---|
| 1 | Purchase document type (EKKO.BSART) vs confirmed list; yellow = pending -> exception, no WHT assumed | `services/policy.py`, `scripts/import_po_doc_types.py`, `PO_DOC_TYPE_FILE` | Done - list built from `PO_DOC_TYPE.xlsx` -> `data/po_doc_types.json` (11 confirmed, ZSER + ZCAS confirmed by the business with WHT 194C) |
| 2 | INR only | `policy.currency_exception`, extraction prompt (currency) | Done |
| 3 | EKBE: same reference twice in LFBNR + BWART 102 + other BELNR -> exception (all types) | `policy.evaluate_references` | Done |
| 4 | Only EKKO, EKPO, EKBE | `policy.py`, `rawmaterial.py`, `service.py`, `subcontract.py` | Done (test asserts the tables) |
| 5 | Raw material: Freight / Packing / Insurance rows (no GRN) selected by amount + text, GRN rows untouched | robot `matching.find_charge_rows`, `miro_screen.read_rows(with_blank_ref)` | Done |
| 6 | Service: PO, GRN (5000...), Service Entry Sheet = EKBE.LFBNR (2...), one consolidated amount, WHT 194C only | `services/service.py`, `validate.py`, robot `plan_selection` / `wht_code` | Done |
| 7 | Material + Subcontract unchanged | existing tests pass | Done |
| 8 | Exception folders + file naming | section 3 | Done |

## 2. Configuration (.env)
`SERVICE_PO_SERIES=71,81,82` - `CURRENCY_INR_ONLY=true` - `PO_DOC_TYPE_FILE=data/po_doc_types.json` - `EKBE_REVERSAL_CHECK=true`
Build the mapping: `python scripts/import_po_doc_types.py "<Purchase Document Type>.xlsx" data/po_doc_types.json`
(yellow-filled rows become `pending`). Empty `PO_DOC_TYPE_FILE` = BSART check OFF.

## 3. Exception folders and file names
`invoices/exception/<folder>/<original file name>` - the file is never renamed in exception folders (a clash gets a timestamp in front).

| Folder | Reason |
|---|---|
| `ocr_error` | extraction failed, duplicate, mandatory data missing (BLOCKED), reference details cannot be identified |
| `sap_error` | robot / SAP error while posting |
| `po_series_mismatch` | PO series not allowed (`PO_SERIES` / `BLOCKED_PO_SERIES`) |
| `grn_date_exception` | GRN dated after `GRN_CUTOFF_DATE` |
| `currency_exception` | currency is not INR |
| `doc_type_exception` | EKKO.BSART not in the confirmed list, or not readable |
| `doc_type_pending` | EKKO.BSART is in the list but unconfirmed (yellow) |
| `ekbe_reversal_exception` | EKBE shows the GRN / Service Entry Sheet reversed (102) |

Posted invoices: `invoices/output/<GRN>_<JournalEntry>_<InvoiceNo>.pdf` (renamed once, after a successful post).
Amount / quantity differences (including the service consolidated amount) are NOT exceptions: the invoice stays in the Reconcile queue and is not posted until fixed.

## 4. Test list
Backend `tests/test_policy.py` (INR, BSART allowed / pending / unknown / off, EKBE 102, SES reversal, service amount + SES + ambiguity, tables used);
robot `tests/test_matching.py` (charge rows by amount + text, ambiguity, charges inside GR, service by SES, missing SES, consolidated amount, 194C).
Not tested here: a real SAP GUI / data lake (needs the KTFL machine) - run each of the 4 invoice types once in MIRO simulate mode first.
