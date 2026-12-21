"""Builds the purchase document type mapping (EKKO.BSART) from the business Excel list.

    python scripts/import_po_doc_types.py "Purchase Document Type.xlsx" data/po_doc_types.json [ZSER=194C,ZCAS=194C]

Then set  PO_DOC_TYPE_FILE=data/po_doc_types.json  in .env.   (No file configured = the BSART check is OFF.)

Reading rules (first sheet, or every sheet):
  * header row = the first row that has a cell like 'Doc Type' / 'Document Type' / 'BSART' / 'Type'
  * the document type code is the value under that column (2-4 letters / digits, e.g. NB, ZSC)
  * 'Description' column (optional), 'WHT' / 'TDS' / 'Section' column (optional) are copied
  * a row whose cells are filled YELLOW = pending / unconfirmed -> status "pending" (exception, no WHT assumed)
  * every other row = status "confirmed"
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook

YELLOW = re.compile(r"^(FF|00)?(FFFF00|FFFF99|FFFFCC|FFF2CC|FFEB9C|FFD966|FFE699)$", re.I)


def _is_yellow(cell) -> bool:
    f = cell.fill
    if f is None or f.fill_type in (None, "none"):
        return False
    c = f.fgColor
    if c is None:
        return False
    if c.type == "rgb" and isinstance(c.rgb, str):
        if YELLOW.match(c.rgb):
            return True
        m = re.fullmatch(r"(?:FF|00)?([0-9A-F]{2})([0-9A-F]{2})([0-9A-F]{2})", c.rgb.upper())
        if m:
            r, g, b = (int(x, 16) for x in m.groups())
            return r > 200 and g > 190 and b < 170 and not (r > 240 and g > 240 and b > 240)
    if c.type == "indexed" and c.indexed in (5, 13, 43, 44):
        return True
    return False


def _is_marked(cell) -> bool:
    """A cell filled with a colour (the business marks the CONFIRMED document types with a light fill; the grey header row does not count)."""
    f = cell.fill
    if f is None or f.fill_type in (None, "none"):
        return False
    c = f.fgColor
    return not (c is not None and c.type == "rgb" and isinstance(c.rgb, str) and c.rgb.upper().endswith("DDDDDD"))


def main(src: str, dst: str, confirm: str = "") -> None:
    """Reads every sheet that has a 'Purchasing Doc. Type' (BSART) column.
    * If some rows of a sheet are colour-marked, ONLY those rows are the list (the others are just the full SAP T161 dump).
    * 'type' (invoice type): description has 'service' -> SERVICE; a 194C cell -> SUBCONTRACT; else MATERIAL.
    * An amber / yellow cell in a row = pending (that row's WHT is not confirmed) -> status "pending".
    * 194C / 194Q / APPLICABLE / NOT APPLICABLE cells of the row give the WHT: 194C when a 194C cell is filled, else 194Q when applicable."""
    wb = load_workbook(src, data_only=True)
    out: dict[str, dict] = {}
    for ws in wb.worksheets:
        head, code_col, desc_col = None, None, None
        rows = []
        for r in ws.iter_rows():
            vals = [str(c.value or "").strip() for c in r]
            if head is None:
                for i, v in enumerate(vals):
                    k = v.lower().replace("_", " ").replace(".", "").strip()
                    if k in ("doc type", "document type", "bsart", "po doc type", "po document type", "purchase document type",
                             "purchasing doc type", "purchasing document type", "type"):
                        head, code_col = r[0].row, i
                    elif k.startswith("doc type desc") or k.startswith("desc"):
                        desc_col = i
                continue
            code = vals[code_col].upper() if code_col is not None and code_col < len(vals) else ""
            if re.fullmatch(r"[A-Z0-9]{2,4}", code):
                rows.append((r, vals, code))
        marked = [x for x in rows if _is_marked(x[0][code_col])]
        for r, vals, code in (marked or rows):
            pending = any(_is_yellow(c) for c in r if c.value not in (None, "") or True)
            has_c = any(v.upper() == "194C" for v in vals)
            has_q = any(v.upper() == "194Q" for v in vals) and not any("NOT APPLICABLE" in v.upper() for v in vals)
            e = out.setdefault(code, {"description": "", "wht": "", "status": "confirmed", "sheet": ws.title})
            e["description"] = e["description"] or (vals[desc_col] if desc_col is not None else "")
            if pending:
                e["status"] = "pending"
            wht = "194C" if has_c else ("194Q" if has_q else "")
            e["wht"] = e["wht"] or wht
    for e in out.values():                                       # invoice type of the document type
        e["type"] = "SERVICE" if "service" in (e["description"] or "").lower() else "SUBCONTRACT" if e["wht"] == "194C" else "MATERIAL"
    for pair in [x for x in confirm.split(",") if x.strip()]:      # business decision: ZSER=194C,ZCAS=194C confirms pending types
        code, _, wht = pair.partition("=")
        if code.strip().upper() in out:
            out[code.strip().upper()].update(status="confirmed", wht=wht.strip())            # the type stays: SERVICE / SUBCONTRACT / MATERIAL
    for e in out.values():
        if e["status"] == "pending":
            e["wht"] = ""                                        # no WHT is assumed for a pending document type
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    Path(dst).write_text(json.dumps({"source": Path(src).name, "generated": datetime.now().isoformat(timespec="seconds"),
                                     "doc_types": dict(sorted(out.items()))}, indent=2, ensure_ascii=False), encoding="utf-8")
    n_ok = sum(v["status"] == "confirmed" for v in out.values())
    print(f"{len(out)} document types: {n_ok} confirmed, {len(out) - n_ok} pending (yellow) -> {dst}")


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else "")
