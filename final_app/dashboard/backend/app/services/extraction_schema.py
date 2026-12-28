"""Pydantic schema of the main invoice read.

It is used twice: (1) as the JSON schema Ollama is asked to follow, (2) to validate / clean the answer.
The model may answer null for anything it cannot see; a value that cannot be parsed becomes null and is
listed for manual review - it is never repaired by guessing.
"""
from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError  # noqa: F401  (ValidationError is re-exported)

_NULL_WORDS = {"", "null", "none", "n/a", "na", "nil", "-", "--", "not visible", "not printed", "unknown"}
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?|\.\d+")


class LineItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    item: str | None = None
    quantity: float | None = None
    uom: str | None = None
    rate: float | None = None
    hsn_sac: str | None = None
    amount: float | None = None
    freight_amount: float | None = None          # raw material: per-row Freight / Packing / Insurance columns
    packing_amount: float | None = None
    insurance_amount: float | None = None


class UnclearField(BaseModel):
    model_config = ConfigDict(extra="ignore")

    field: str
    reason: str = ""


class InvoiceExtraction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    vendor: str | None = None
    gstin: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    po_number_raw: str | None = None
    handwritten_po_raw: str | None = None
    vendor_code: str | None = None
    plant_hint: str | None = None
    hsn_sac: str | None = None
    currency: str | None = None
    subtotal: float | None = None
    cgst: float | None = None
    sgst: float | None = None
    igst: float | None = None
    round_off: float | None = None
    other_charges: float | None = None
    freight_charge: float | None = None
    loading_packing_charge: float | None = None
    insurance_charge: float | None = None
    total: float | None = None
    lines: list[LineItem] = Field(default_factory=list)
    handwritten_references: str | None = None
    unclear_fields: list[UnclearField] = Field(default_factory=list)


_AMOUNTS = ("subtotal", "cgst", "sgst", "igst", "round_off", "other_charges", "freight_charge",
            "loading_packing_charge", "insurance_charge", "total")
_LINE_AMOUNTS = ("quantity", "rate", "amount", "freight_amount", "packing_amount", "insurance_amount")
_CORE = ("vendor", "invoice_number", "total", "subtotal", "lines", "gstin")


def json_schema(model: type[BaseModel] = InvoiceExtraction) -> dict:
    """Schema for Ollama's `format`. Every key is required (null allowed), otherwise "{}" would be a legal answer."""
    schema = model.model_json_schema()
    for part in [schema, *schema.get("$defs", {}).values()]:
        part["required"] = list(part.get("properties", {}))
    return schema


def parse_number(v) -> tuple[float | None, bool]:
    """(value, ok). "1,42,115.00" / "(-)0.45" / "Rs. 500/-" are read; two different numbers in one field are not."""
    if v is None or isinstance(v, bool):
        return None, v is None
    if isinstance(v, (int, float)):
        return float(v), True
    s = str(v).strip()
    if s.lower() in _NULL_WORDS:
        return None, True
    found = _NUMBER.findall(s)
    if len(found) != 1:
        return None, False
    head = s[: s.index(found[0])]
    negative = "-" in head or (head.strip().endswith("(") and ")" in s)
    value = float(found[0].replace(",", ""))
    return (-value if negative else value), True


def _text(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        v = ", ".join(str(x) for x in v if x is not None)
    s = str(v).strip()
    return None if s.lower() in _NULL_WORDS else s


def parse_extraction(raw: dict) -> tuple[dict, list[dict]]:
    """Validate one model answer -> (clean dict, review flags). Raises ValueError when it is not an invoice answer."""
    if not isinstance(raw, dict) or not any(k in raw for k in _CORE):
        raise ValueError("answer does not have the invoice keys")
    flags: list[dict] = []

    def number(owner: dict, key: str, label: str) -> None:
        value, ok = parse_number(owner.get(key))
        if not ok:
            flags.append({"field": label, "reason": f"unreadable number '{owner.get(key)}'"})
        owner[key] = value

    data = dict(raw)
    for key, spec in InvoiceExtraction.model_fields.items():
        if key in _AMOUNTS:
            number(data, key, key)
        elif key not in ("lines", "unclear_fields") and key in data:
            data[key] = _text(data[key])

    lines = []
    for i, line in enumerate(data.get("lines") or [], 1):
        if not isinstance(line, dict):
            flags.append({"field": "lines", "reason": f"line {i} is not readable"})
            continue
        line = dict(line)
        line["item"] = _text(line.get("item") or line.get("description"))
        line["uom"], line["hsn_sac"] = _text(line.get("uom")), _text(line.get("hsn_sac"))
        for key in _LINE_AMOUNTS:
            number(line, key, "lines")
        lines.append(line)
    data["lines"] = lines

    data["unclear_fields"] = [{"field": str(u.get("field") or "").strip(), "reason": str(u.get("reason") or "")[:120]}
                              for u in (data.get("unclear_fields") or []) if isinstance(u, dict) and u.get("field")]
    return InvoiceExtraction.model_validate(data).model_dump(), flags
