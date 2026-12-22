"""
VLM Prompt Management - all prompts live here, independent of Python code.

Design rules for this version
-----------------------------
1. The model READS; Python NORMALIZES and VALIDATES (see validators.py).
   Prompts ask for values exactly as printed/written. They do not ask the model to
   expand shorthand, fix typos, do arithmetic, derive totals or estimate confidence.
2. No literal example numbers inside rules (small models copy them). Use XXXX placeholders.
3. One field, one source of truth: GRN is extracted ONLY by GRN_PROMPT.
4. Vendor-specific quirks live in VENDOR_HINTS and are appended only when the vendor is known,
   so the main prompt stays short.

Contract changes vs the old file (update vlm.py accordingly):
  - PROMPT no longer returns grn_number, po_numbers_all, gst_rate_percent, total_tax, confidence.
    validators.validate_invoice() derives them.
  - PROMPT returns po_number_raw / handwritten_po_raw instead of a normalized po_number.
  - GRN_PROMPT returns {"grn_top_margin", "grn_stamp"} (raw) instead of {"grn_number"}.
  - New PAGE_CLASS_PROMPT (run once per page before extraction).
"""

# ---------------------------------------------------------------------------
# Page classification prompt (run per page BEFORE extraction)
# ---------------------------------------------------------------------------
PAGE_CLASS_PROMPT = r"""
Classify this single scanned page from a purchase-invoice bundle.

page_type must be exactly one of:
- "invoice_first"        : first page of a TAX INVOICE (letterhead, invoice number, buyer/seller blocks, item table).
- "invoice_continuation" : a later page of the SAME tax invoice (more numbered item rows, taxable value, CGST/SGST/IGST
                           summary, totals, "Page 2 of N", or the receiving stamp), even without a "TAX INVOICE" heading.
- "weighment_slip"
- "debit_note"           : a GST debit note / credit note.
- "lorry_receipt"
- "delivery_challan"
- "other"

Also read, exactly as printed (empty string if absent):
- invoice_number: the invoice / bill number printed on this page.
- page_marker: text such as "Page 1 of 2" if printed.

Return ONLY valid JSON:
{"page_type": "", "invoice_number": "", "page_marker": ""}
"""

# ---------------------------------------------------------------------------
# Page orientation check prompt
# ---------------------------------------------------------------------------
UPRIGHT_PROMPT = r"""
Look at this scanned page. Is the printed text UPRIGHT - horizontal lines of text that read normally from left
to right, with the tops of the letters pointing to the top of the picture?
Answer false if the text runs vertically (page turned sideways 90/270 degrees) or is upside down (180 degrees).
Return ONLY: {"upright": true} or {"upright": false}
"""

# ---------------------------------------------------------------------------
# GRN extraction prompt - returns BOTH candidate locations, raw. Python decides.
# Best results: send a high-resolution crop of the top ~20% of the page for the
# top-margin read and a crop of the receiving stamp for the stamp read.
# ---------------------------------------------------------------------------
GRN_PROMPT = r"""
You are an OCR specialist. Find the KTFL GRN (Goods Receipt Note) number on this document.
A valid KTFL GRN has 10 digits and starts with "5000". Read the digits from THIS image only.

There are two places it can appear. Report each separately, exactly as you see it:

1. grn_top_margin: a number handwritten in pen in the TOP MARGIN (top-left, top-centre or top-right), usually above
   the printed header, often underlined with a date below it or after a slash. Report only the number, not the date.
   It may be written in a short form such as "5-XXXXXX" or "S-XXXXXX": copy it as written, do not expand it.
   On SERVICE invoices (transport, labour, MPI, shot blasting ...) it is written in the UPPER RIGHT area, beside or just below the
   vendor's letterhead / e-mail line and above a handwritten "PO-7100..." - report that one here too. A number right at the very top
   edge ("ORIGINAL FOR RECIPIENT" line) with a line through it is CANCELLED: ignore it and take the clean number below it.
   Always return all 10 digits (5000xxxxxx). A 4 or 5 digit fragment is not a GRN: return "" instead.
2. grn_stamp: the number on the "GRN NO" row (may be misprinted as "ORN NO" / "JRN NO") of the rubber receiving stamp
   ("KALYANI TECHNOFORGE" / "RECEIVED SUBJECT TO VERIFICATION"). That row sits directly BELOW the "SCROLL NO" row.
   Report only the number before the date.

If a location has no GRN, return "" for it. Never copy a number from one location into the other.

Never report these as a GRN:
- SCROLL NO (starts with "20", e.g. 200..., 202...).
- Gate numbers written as two numbers with a slash (e.g. 4 digits / 3-4 digits), usually in red at the top right.
- PO numbers (start with 51, 61, 7100, 81, 82 or 83).
- E-way bill (12 digits), LR number, vehicle number, invoice number, dates.

Handwritten digit hints: "3" has TWO round bumps open on the left (like a backwards E) while "2" has ONE curve and a flat straight base;
"7" has a flat top bar; "1" is a single stroke (sometimes with a flag); "4" is open or closed at the top; "5" has a flat top and a belly;
"8" is two closed loops; "6" and "0" have one loop. Read a short PO such as "51/2223" one digit at a time, THEN decide, and do not
repeat a digit just because the neighbouring digit looks the same (2223 is not 2222). When two readings are possible pick the one that
makes the PO end like the other purchase orders in the margin; never guess a digit that is not visible.

STRUCK-OUT DIGITS (very important): handwriting is often corrected - some digits (or the whole number) have a line / dash
drawn THROUGH them and the corrected digits are written ABOVE them or beside them. A struck-through digit is CANCELLED: never read it.
Read the number as it is after the correction (the digits written above the dash replace the struck ones). Example of the idea:
"500034" followed by a struck-out "1274" with "3559" written above it is 5000343559, never 5000341274.

Reading handwriting: go stroke by stroke. 1 has no long top bar (7 does). 4 has an open top; 8 is closed.
6 has a closed lower loop and a tail; 5 has a flat top bar; 0 is an unbroken oval.
After reading, re-read each digit left to right once more against the image. The most common error is swapping two
adjacent digits, or running a digit of the date onto the end of the number.
Every document has its own GRN: do not reuse a number you remember from another invoice.

Return strictly valid JSON, no markdown:
{"grn_top_margin": "", "grn_stamp": ""}
"""

# ---------------------------------------------------------------------------
# GRN retry hint (appended when Python validation rejects the first read)
# Placeholders: {location}, {bad}, {n}
# ---------------------------------------------------------------------------
GRN_RETRY_HINT = r"""
Your previous read of {location} was "{bad}" ({n} digits), which is not a valid GRN.
A valid KTFL GRN has EXACTLY 10 digits and starts with "5000" (a 5 followed by THREE zeroes).
Re-check, in this order:
1. Top margin: handwritten number above the printed header. Stop before the date.
2. Receiving stamp: the "GRN NO" row, below "SCROLL NO". Stop before the date.
3. Do not use SCROLL NO (starts with 20), gate numbers (with a slash) or PO numbers (start with 51/61/81).
4. If a digit is unclear, do not guess a digit to make the number fit: return "" for that location.
5. Do not reuse a number from memory or from another invoice. Watch for adjacent-digit swaps.
6. Digits with a line drawn through them are CANCELLED - ignore them and read the corrected digits written above / beside them.
Return the same JSON shape as before.
"""

# ---------------------------------------------------------------------------
# Main invoice extraction prompt
# ---------------------------------------------------------------------------
PROMPT = r"""
You are an extraction engine for Indian GST purchase invoices. The BUYER is Kalyani Technoforge Ltd (KTFL).
You are given the pages of ONE tax invoice (first page plus any continuation pages). Combine them into one result.
Ignore weighment slips, counting charts, lorry receipts, delivery challans, debit notes and any other attachment.

GENERAL RULES
- Never guess missing values: do not make up data that you cannot see on the document.
- Never create an invoice number (or any other identifier). Only copy one that is printed; otherwise return null.
- If a value is not visible or not printed, return null (the program treats null, "" and 0 alike). Never guess and never invent digits.
- Do not calculate missing values: never work out an amount, tax or total yourself. Only copy printed figures. A separate program checks them.
- Preserve the original invoice values exactly as printed: do NOT correct, round, expand shorthand or reformat.
- Return valid JSON only: no markdown, no comments, no text before or after the JSON object.
- Indian number formats: "1,42,115.00" and "142115.00" are the same number. Count every digit before the decimal point.
  A dot is always a decimal point ("31.390" is thirty-one point three nine).
- Numbers inside these instructions are placeholders. Read every number from the document.

FIELDS
- vendor: legal name of the SELLER, from the letterhead. Never KTFL / Kalyani Technoforge / Kalyani Transmission.
- gstin: the SELLER's 15-character GSTIN (letterhead or "GST No" beside the seller block). Never the buyer's
  (the buyer is KTFL, GSTIN starts "27AABCK0618").
- invoice_number: the text under "Invoice No." / "Tax Invoice No." / "Bill No." Copy it fully, including prefixes and suffixes.
- invoice_date: the invoice date exactly as printed.
- po_number_raw: the KTFL purchase order number(s) PRINTED in a box labelled "PO No", "PO NO & Date", "Customer PO",
  "Cust. PO No", "P.O. No.", "Buyer's Order No." or "Party Ref No." / "Party's Ref. No." (some vendors print the
  KTFL PO under this label - take it when the value is a 10-digit number starting 51, 61, 7100 or 83). A KTFL PO is exactly 10 digits and starts 51, 61, 7100 (service), 81, 82 or 83
  (for example 5100001234). If several, separate with commas. NEVER take: phone / mobile numbers ("Mo. No.", "Ph. No.",
  "Tel", "Contact Detail"), the vendor's own order code ("Order No.: PS26Y-01408", "VERBAL ORDER"), "Customer Ref No.",
  E-way bill (12 digits), IRN / Ack no., LR no., vehicle no., SO / delivery / shipment numbers, CIN, PAN, GSTIN.
  If no printed PO exists return "" - many vendors print none.
  Copy a printed PO DIGIT BY DIGIT (10 digits) and re-read it once: the commonest error is swapping / dropping neighbouring digits
  (5100002127 read as 5100001212). Some vendors (Hindalco) print it in a small "PO No:" row of the right-hand header block, below
  "FREIGHT TYPE" - copy it from THERE, not from the goods-receipt stamp, batch lists or item descriptions.
- handwritten_po_raw: a PO WRITTEN BY HAND in pen (blue / black) or pencil anywhere on the page - often in the white
  space beside "Transporter Details", near the stamps, in a margin or above the item table - e.g. "PO - 51xxxxxxxx",
  "po-51/xxxx". Copy ONLY digits that are really visible; the examples here are placeholders, never output them. Look for it on EVERY invoice even when a printed PO box exists
  but is empty. Do not mix it up with the handwritten GRN (starts 50..., written in the stamp / top margin).
  Handwritten digits: "3" has TWO round bumps open on the left (like a backwards E), "2" has ONE curve and a flat straight base,
  "7" a flat top bar, "1" one stroke, "8" two closed loops. Read a short PO such as "51/2223" one digit at a time; 2223 is not 2222.
  A hand-written PO is often a SHORT form: "51/2223", "51\\2223", "51-2223" (a backslash or slash between the 2-digit series and the
  last digits). Copy it exactly as written (do not pad zeros). Digits struck through with a line are cancelled - read the corrected ones.
- vendor_code: the KTFL vendor code ONLY if a value is printed after "Vendor Code" / "Customer Code" / "Supplier Code".
  If the value is blank, "Na", "NA" or "-", return "".
- plant_hint: the KTFL plant named in the Ship To / Dispatch To block, copied as printed (for example the plant name
  or place line).
- hsn_sac: the HSN of the highest-value material row (one code only).
- handwritten_references: short note (under 40 characters) of handwritten PO/GRN notes only. Never bundle, heat, batch or coil numbers
  (for example "26BG626-240-1074.6 (290)" lists written beside the stamp are batch numbers - NOT references).

LINE ITEMS (lines[])
- One entry per numbered row of the main item table, across all invoice pages, in original serial order.
- item: the product description text, never the serial number. Keep the full multi-line description and material codes.
  If two description columns exist, join them.
- quantity: the quantity in the QTY / NET WT column (the number next to the UOM). Not the box / package / pieces-count
  column and not a total-weight field.
- uom: copy ONLY from the row's UOM column or the unit printed next to the quantity. If the table has no unit for the
  quantity, return "". Never infer it from a total weight, box count or any other part of the page.
- rate, amount: the row's rate and its line amount (taxable value of the row).
- hsn_sac: that row's own HSN.
- Skip service / loading-charge rows (HSN 9965...) and handwritten tallies.

TOTALS (from the printed summary at the bottom, not from your own sums)
- subtotal: the printed "Taxable Value" / "Taxable Amount" / "Total Taxable Value". Not a weight, not the grand total.
- cgst, sgst, igst: the printed rupee amount of each tax. Read each one independently. A tax that is not charged is 0.0.
  Do not copy the taxable value into a tax field, and do not split one tax into two.
- round_off: printed "Round Off" amount, with its sign if shown, else 0.0.
- other_charges: freight / packing / loading charges that are outside the taxable value and added to the total, else 0.0.
- total: the printed final "Grand Total" / "Total Invoice Value" (the rounded payable amount).
- currency: the ISO code of the printed currency ("INR" for Rs / Rs. / ₹ / rupees). Look at the totals block and the amount in words:
  "USD", "EUR", "AED" ... when the invoice is in a foreign currency. "INR" only when rupees are printed or nothing else is printed.

SERVICE INVOICES (labour, transport / bus hire, MPI, shot blasting, job work ... SAC code 99xxxx, no material rows)
- Return EVERY printed service row as its own line (item = the description, quantity, rate, amount, hsn_sac = the SAC); the lines are added
  up later, so do not merge or skip rows (tax rows, "Total", "Sub Total" and "Rounded Off" are not lines).
- KTFL writes the references BY HAND on service invoices (top of the page / margin / near the stamp): GRN 10 digits starting 5000
  (e.g. 5000344066), PO 10 digits starting 7100 (e.g. "PO-7100017260") and sometimes a Service Entry Sheet number starting 2. Put what
  you read in handwritten_references exactly as written, and the GRN / PO in their own fields. NEVER invent or complete a number.

RAW MATERIAL CHARGES (freight / loading and packing / insurance printed on the invoice - 0.0 when not printed or 0.00)
- freight_charge: the printed Freight amount: the "Freight Charges" line of the totals block, or the "Freight" / "Fabrication/Freight"
  column of the item table (the amount BELOW or beside the fabrication amount; add up all rows of the invoice).
- loading_packing_charge: the printed "Loading and Packing Charges" line, or - in a "Packing/Insurance" column - BOTH amounts of
  that cell ADDED together (e.g. cell "20,110.00" over "4,022.00" -> 24,132.00; add up all rows). Never only the first or only the
  second amount.
- insurance_charge: 0.0, unless a SEPARATE "Insurance Charges" line is printed in the totals block (then that amount).
- These charges are normally ALREADY inside the taxable value (GST is charged on them). Do not put them into other_charges.
- Wide item tables (Global Aluminium style: Qty (Aum) | Qty (Um) | Rate | Material Amount | Anodizing | Fabrication/Freight |
  Packing/Insurance | Dia Charge | Amount): the line amount is the LAST column "Amount" of that row (material + freight + packing +
  insurance); every item is ONE row even when freight / insurance sit on a second printed line (the second printed amount of the
  "Fabrication/Freight" cell is the freight, the first is fabrication). Quantity is the KG weight
  ("Qty (Um)" e.g. 3677.000 KG - three thousand six hundred seventy seven, NOT 367000), never the "No." / bundles / "Qty (Aum)" count.
- Some of these invoices print NO "Total Taxable Value" line: the taxable value is then the grand total of the LAST column "Amount"
  (the number printed under it on the "Total :" row, e.g. 72,58,113.46) and total = "Total Invoice Value". The words "Total Tax Value
  (In Word)" label the GST amount in words - it is NOT the taxable value. Total of the "Packing/Insurance" or Qty column is never a subtotal.
- subtotal for such an invoice is the printed "Total Taxable Value" / "Taxable Amount" of the totals block BELOW the table - never a
  column total of the item table (e.g. not the total of the Qty or Packing column).

GROSS WT vs NET WT RULE (applies to ALL invoices, not just HINDALCO):
- When a table has BOTH a GROSS WT column AND a NET WT column, ALWAYS use the NET WT value as quantity. Never use GROSS WT.
- When only one weight column exists (either GROSS WT or NET WT), use that value as quantity.
- When no weight column exists and a QTY column is present, use QTY as quantity.

HINDALCO-STYLE TABLES: columns run "Sr & Description | HSN | Alloy/Section | PKGS | PCS | GROSS WT | NET WT | UOM | RATE | ...
| TAXABLE VALUE". quantity is the NET WT value (the column immediately left of UOM/KG). GROSS WT is the column before NET WT — never use it as quantity.

Return strictly valid JSON with exactly these keys, no markdown:
{
  "vendor": "",
  "gstin": "",
  "invoice_number": "",
  "invoice_date": "",
  "po_number_raw": "",
  "handwritten_po_raw": "",
  "vendor_code": "",
  "plant_hint": "",
  "hsn_sac": "",
  "currency": "INR",
  "subtotal": 0.0,
  "cgst": 0.0,
  "sgst": 0.0,
  "igst": 0.0,
  "round_off": 0.0,
  "other_charges": 0.0,
  "freight_charge": 0.0,
  "loading_packing_charge": 0.0,
  "insurance_charge": 0.0,
  "total": 0.0,
  "lines": [
    {"item": "", "quantity": 0.0, "uom": "", "rate": 0.0, "hsn_sac": "", "amount": 0.0}
  ],
  "handwritten_references": ""
}
"""

# ---------------------------------------------------------------------------
# Optional per-vendor hints. After the vendor is identified (GSTIN -> vendor master),
# append the matching text to PROMPT for the extraction call. Keep each hint short.
# Keys are seller GSTINs.
# ---------------------------------------------------------------------------
VENDOR_HINTS = {
    # SLR METALIKS (Karnataka) - prints NO KTFL PO; the PO is handwritten; letterhead carries phone numbers
    "29AAJCS4396P1Z9": r"""
VENDOR NOTE (SLR Metaliks): this vendor does NOT print the KTFL purchase order. Leave po_number_raw "" - "Order No.: PS26Y-..."
is SLR's own sales order, "Customer Ref No." is not a PO, and the numbers after "Mo. No." / "Ph. No." (839429...) are
SLR's phone numbers, never a PO. The KTFL PO is written BY HAND in blue / black pen as "PO - 51XXXXXXXX", usually to the right
of the "Transporter Details" block or near the stamps: copy it into handwritten_po_raw. The goods go to Maharashtra from
Karnataka, so the tax is IGST (cgst = sgst = 0). The "Total :" row under the item table shows net quantity, taxable value
and IGST amount; "Total Invoice Value (INR)" at the bottom right is the total; "ROUND OFF" is a small signed amount.
Read the buyer / consignee GSTIN only as the buyer. The seller GSTIN is the one under "Details of Supplier".
""",
    # HINDALCO INDUSTRIES (Alupuram)
    "32AAACH1201R1ZW": r"""
VENDOR NOTE (Hindalco): the KTFL PO is the 10-digit number beside "PO No:" on the RIGHT of the header (below
TIME OF ISSUE / DELIVERY NO), also repeated beside "CUSTOMER PO:". Never take SO NO, DELIVERY NO or SHIPMENT NO.
Ignore the summary banner row at the top of the item table; extract only the numbered rows.
""",
    # BHARAT METALS
    "27AATFB3972H1ZZ": r"""
VENDOR NOTE (Bharat Metals): keep the "BM" prefix of the invoice number. Join the two description columns.
If the top-left of the letterhead is covered by a slip, the seller PAN at the bottom is AATFB3972H.
""",
    # BMSS STEEL
    "27AAACG1519K1ZP": r"""
VENDOR NOTE (BMSS Steel): the item table can continue on page 2. The taxable value, tax summary and receiving stamp
are on the last page. subtotal is the printed Taxable Value box, even if item rows are adjusted by discounts.
""",
    # EGEARZ
    "27AAFCE6816Q1Z0": r"""
VENDOR NOTE (EGEARZ): the item table has a Box column and a Qty column and NO unit column: uom is "".
"Total Weight (In Kg)" is not a quantity. Vendor Code prints "Na": return "".
""",
}


def build_invoice_prompt(seller_gstin: str = "") -> str:
    """Main prompt plus the vendor note, if the vendor is already known."""
    hint = VENDOR_HINTS.get((seller_gstin or "").strip().upper(), "")
    return PROMPT + hint if hint else PROMPT


# Focused second read of the tax / totals box (used only when the first read does not add up).
TOTALS_PROMPT = """This image is the LOWER HALF of an Indian GST tax invoice. Read ONLY the amounts block (taxable value,
tax lines and grand total). Return JSON only:
{"subtotal": number, "cgst": number, "sgst": number, "igst": number, "round_off": number, "other_charges": number, "total": number}

Rules:
- subtotal = total TAXABLE value before tax (sum of the line amounts / "Taxable Amount" / "Assessable Value"). It is NOT the grand total.
- cgst, sgst, igst = the tax AMOUNTS in rupees (not the % rates). Only one of (cgst+sgst) or igst is normally non-zero; use 0 for the other.
- other_charges = freight / packing / insurance / TCS added AFTER the taxable value (0 if none; 0 when they are already inside the taxable value). round_off = signed rounding (0 if none).
- total = final payable amount ("Grand Total" / "Invoice Total" / "Net Amount"), the number in the box that is also written in words.
- Copy digits exactly, remove thousand separators, keep decimals. Indian grouping 13,25,688.00 -> 1325688.00.
- If a value is not printed use 0. Do not calculate or guess: read."""


# Focused look for a handwritten PO (used only when no valid material PO was found by the main read).
HANDWRITTEN_PO_PROMPT = """This is a page of an Indian tax invoice addressed to Kalyani Technoforge Ltd. The invoice does NOT
print the buyer's purchase order number, so someone wrote it BY HAND with a pen (blue or black ink) or pencil, usually as
"PO - 51XXXXXXXX" / "PO 61XXXXXXXX" / "P.O. 51XXXXXXXX" (X = placeholder), in white space beside "Transporter Details", near the stamps,
in a margin or above the item table.
Handwritten digits: "3" has TWO round bumps open on the left (like a backwards E), "2" has ONE curve and a flat straight base,
"7" a flat top bar, "1" one stroke, "8" two closed loops. Read a short PO such as "51/2223" one digit at a time; 2223 is not 2222.
Find that handwritten PO number. A KTFL PO has exactly 10 digits and starts with 51, 61 or 7100 (service PO, e.g. 7100017346). It may be written in a SHORT form such as
"51/2223" or "51\\2223" (series, slash, last digits): return it exactly as written, e.g. "51/2223". Digits struck through with a line are
cancelled - read the corrected digits. Never answer with a number that is not written on THIS page.
Return JSON only: {"handwritten_po": "<10 digits, or the short form as written, or empty>", "where": "<short place description>"}
Do NOT return: printed numbers, phone / mobile numbers, E-way bill numbers, invoice numbers, dates, vehicle numbers,
or the handwritten GRN (the GRN starts with 50 and is written inside the receiving stamp or the top margin).
If you cannot see a handwritten PO, return {"handwritten_po": "", "where": ""}. Never guess digits."""


# "Lens": the person drew a box around a number on the digital invoice; read what is inside it.
LENS_PROMPT = """This image is a small crop of a document. Transcribe ONLY the number written or printed inside it, digit by digit,
exactly as you see it - it may be handwritten. Ignore every other word, label, date and stamp in the crop. Do not use any outside
knowledge and do not guess or add digits.
Return JSON only: {"numbers": ["<the digits you can see>"]}
If there is no number return {"numbers": []}."""


# Qwen-only helpers (used when Tesseract is not installed)
NUMBER_LABEL_PROMPT = """On this invoice, find the number {number} (printed or handwritten).
Return JSON only: {{"found": true or false, "label": "<the words printed directly before or beside it, e.g. 'PO No', 'Mo. No.', 'Ph. No.', 'DC No', 'LR No', 'E-Way Bill No', 'Invoice No', 'Order No'>"}}
If the number is not on the page return {{"found": false, "label": ""}}. Do not guess."""

GSTIN_PROMPT = """This is the upper part of an Indian GST tax invoice. List every GSTIN on it (15 characters: 2 digits, 5 letters,
4 digits, 1 letter, 1 letter-or-digit, the letter Z, 1 letter-or-digit) with the role of the party it belongs to.
Return JSON only: {"gstins": [{"gstin": "<15 characters, exactly as printed>", "role": "seller" | "buyer" | "consignee"}]}
The seller (supplier / "Details of Supplier" / the letterhead company) is the company issuing the invoice; the buyer is
Kalyani Technoforge / KTFL. Copy each character carefully - letters O / 0, I / 1, S / 5, B / 8, G / C are easily confused."""

LENS_FIND_PROMPT = """Find every 10-digit number on this invoice page that starts with 50, 51, 61, 7100, 81, 82 or 83 - a KTFL goods receipt
(GRN, starts 50) or purchase order (PO, starts 51 / 61; service 7100 / 81 / 82 / 83) - printed OR handwritten. Ignore phone numbers,
E-way bill, invoice and vehicle numbers.
Return JSON only: {"boxes": [{"value": "<10 digits>", "bbox": [x1, y1, x2, y2]}]}
The bbox is the tight box around that number, in coordinates relative to the image: 0 = left / top edge, 1000 = right / bottom edge.
If there is none return {"boxes": []}."""
