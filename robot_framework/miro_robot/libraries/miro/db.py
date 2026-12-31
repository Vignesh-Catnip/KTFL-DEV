"""
PostgreSQL access for the MIRO robot (same database the extractor writes to).

Adds MIRO tracking columns to `invoices` (idempotent) and records every outcome in
`invoices` + `audit_logs`, so a re-run never posts the same invoice twice.

miro_status lifecycle
    NULL / ''      -> not yet processed
    IN_PROGRESS    -> claimed by a robot run
    CHECKED        -> CHECK mode: filled + balance verified, nothing saved in SAP
    PARKED         -> parked in SAP (miro_doc_number filled)
    POSTED         -> posted in SAP (miro_doc_number filled)
    REVIEW         -> data does not agree with SAP (GRN missing, amount gap...) - not retried
    FAILED         -> technical error BEFORE saving - retried up to MIRO_MAX_ATTEMPTS
    UNKNOWN        -> error DURING save - may or may not be posted, check in SAP; never retried
"""
from __future__ import annotations

import json
from typing import Any

import psycopg
from psycopg.rows import dict_row

MIGRATIONS = [
    "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS miro_status VARCHAR(20)",
    "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS miro_doc_number VARCHAR(20)",
    "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS miro_journal_number VARCHAR(20)",
    "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS miro_message TEXT",
    "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS miro_attempts INTEGER DEFAULT 0",
    "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS miro_selected_rows TEXT",
    "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS miro_updated_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS ix_invoices_miro_status ON invoices (miro_status)",
]

FINAL_STATUSES = ("CHECKED", "PARKED", "POSTED", "REVIEW", "FAILED", "UNKNOWN")


class MiroDb:
    def __init__(self, conninfo: str):
        self.conninfo = conninfo
        self.conn: psycopg.Connection | None = None

    # ------------------------------------------------------------ connection
    def connect(self) -> None:
        self.conn = psycopg.connect(self.conninfo, row_factory=dict_row, autocommit=False)
        with self.conn.cursor() as cur:
            for sql in MIGRATIONS:
                cur.execute(sql)
        self.conn.commit()

    def _doc_cols(self) -> str:
        """', doc_type, doc_type_desc, freight_charge ...' for the optional invoices columns the dashboard has added
        (Details-tab Doc. Type; raw material freight / loading & packing / insurance)."""
        if getattr(self, "_doc_cols_cache", None) is None:
            with self._cur() as cur:
                cur.execute("""SELECT column_name FROM information_schema.columns
                                WHERE table_name = 'invoices' AND column_name IN
                                ('doc_type', 'doc_type_desc', 'freight_charge', 'loading_packing_charge', 'insurance_charge', 'service_entry_sheet', 'po_doc_type', 'invoice_type')""")
                have = {r["column_name"] for r in cur.fetchall()}
            self.conn.commit()
            self._doc_cols_cache = "".join(f", {c}" for c in ("doc_type", "doc_type_desc", "freight_charge", "loading_packing_charge", "insurance_charge", "service_entry_sheet", "po_doc_type", "invoice_type") if c in have)
        return self._doc_cols_cache


    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _cur(self):
        if self.conn is None or self.conn.closed:
            self.connect()
        return self.conn.cursor()

    # ------------------------------------------------------------ reading
    def pending_invoices(self, source_status: str, mode: str, max_attempts: int, limit: int,
                         invoice_id: int | None = None) -> list[dict]:
        """MATCHED invoices that still need MIRO work in this mode (only the ones queued for the robot: pushed_at).

        CHECK mode is a dry run: each invoice is checked ONCE (its result is in audit_logs); it is taken again only
        when it was changed or pushed again since."""

        doc_cols = self._doc_cols()
        # Optional single-invoice filter (used when dashboard re-queues one invoice)
        id_filter = "AND id = %(inv_id)s" if invoice_id is not None else ""

        pushed_filter = "" if invoice_id is not None else "AND pushed_at IS NOT NULL"
        checked_filter = "" if invoice_id is not None else """AND NOT EXISTS (
                   SELECT 1 FROM audit_logs a WHERE a.invoice_id = invoices.id AND a.action LIKE 'MIRO_CHECK_%%'
                      AND a.created_at >= COALESCE(invoices.updated_at, '-infinity'::timestamptz) - INTERVAL '3 seconds')"""
        if mode == "CHECK":
            sql = f"""
            SELECT id, invoice_number, invoice_date, po_number, grn_number, vendor, vendor_code,
                   updated_at, currency, subtotal, tax, total, gst_tax_code, sap_tax_code, plant_code, hsn_sac, tax_code, business_place{doc_cols},

                   COALESCE(miro_status, '') AS miro_status, COALESCE(miro_attempts, 0) AS miro_attempts
              FROM invoices
             WHERE status = %(st)s
               AND COALESCE(miro_status, '') NOT IN ('POSTED', 'PARKED', 'UNKNOWN', 'IN_PROGRESS')
               {id_filter}
               {pushed_filter}
               {checked_filter}
             ORDER BY id
             LIMIT %(lim)s"""
            with self._cur() as cur:
                cur.execute(sql, {"st": source_status, "lim": limit, "inv_id": invoice_id})
                rows = cur.fetchall()
            self.conn.commit()
            return self._with_doc_type([self._clean(r) for r in rows])

        redo: list[str] = []                 # FAILED is NOT picked again by itself: its PDF is in exception/sap_error and only the
                                             # dashboard "Re-queue" (which clears the status) sends it back. CHECKED is re-picked in PARK/POST.
        sql = f"""
            SELECT id, invoice_number, invoice_date, po_number, grn_number, vendor, vendor_code,
                   updated_at, currency, subtotal, tax, total, gst_tax_code, sap_tax_code, plant_code, hsn_sac, tax_code, business_place{doc_cols},
                   COALESCE(miro_status, '') AS miro_status, COALESCE(miro_attempts, 0) AS miro_attempts
              FROM invoices
             WHERE status = %(st)s
               AND (miro_status IS NULL OR miro_status = ''
                    OR (miro_status = ANY(%(redo)s) AND COALESCE(miro_attempts, 0) < %(max)s)
                    OR (miro_status = 'CHECKED' AND %(mode)s <> 'CHECK'))
               {id_filter}
               {pushed_filter}
             ORDER BY id
             LIMIT %(lim)s"""
        with self._cur() as cur:
            cur.execute(sql, {"st": source_status, "redo": redo, "max": max_attempts,
                              "mode": mode, "lim": limit, "inv_id": invoice_id})
            rows = cur.fetchall()
        self.conn.commit()
        return self._with_doc_type([self._clean(r) for r in rows])

    def _with_doc_type(self, rows: list[dict]) -> list[dict]:
        """An invoice without doc_type gets the Doc. Type of its plant from the dashboard's doc_type_master
        when that plant has exactly one (the same rule the dashboard uses)."""
        for r in rows:
            if str(r.get("doc_type") or "").strip():
                continue
            plant = str(r.get("business_place") or r.get("plant_code") or "").strip()
            if not plant:
                continue
            try:
                with self._cur() as cur:
                    cur.execute("SELECT doc_type, description FROM doc_type_master WHERE plant_code = %s "
                                "ORDER BY doc_type", (plant,))
                    found = cur.fetchall()
                self.conn.commit()
            except Exception:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                continue
            if len(found) == 1:
                r["doc_type"] = str(found[0]["doc_type"] or "").strip()
                r["doc_type_desc"] = str(found[0]["description"] or "").strip()
        return rows

    def invoice_lines(self, invoice_id: int) -> list[dict]:
        with self._cur() as cur:
            cur.execute("""SELECT item, quantity, rate, amount, uom, source, hsn_sac, po_item
                             FROM invoice_lines WHERE invoice_id = %s ORDER BY id""", (invoice_id,))
            rows = cur.fetchall()
        self.conn.commit()
        return [self._clean(r) for r in rows]

    # ------------------------------------------------------------ claiming / results
    def current_status(self, invoice_id: int) -> str:
        """The invoice's MIRO status right now ('' when none) - used to decide whether a retry is safe."""
        with self._cur() as cur:
            cur.execute("SELECT COALESCE(miro_status, '') AS s FROM invoices WHERE id = %s", (invoice_id,))
            row = cur.fetchone()
        self.conn.commit()
        return row["s"] if row else ""

    def claim(self, invoice_id: int, mode: str, max_attempts: int) -> bool:
        """Atomically mark the invoice IN_PROGRESS. False if another run took it or it is done.
        CHECK mode never writes to `invoices` (dry run) - nothing to claim."""
        if mode == "CHECK":
            return True
        with self._cur() as cur:
            cur.execute("""
                UPDATE invoices
                   SET miro_status = 'IN_PROGRESS',
                       miro_attempts = COALESCE(miro_attempts, 0) + 1,
                       miro_updated_at = NOW()
                 WHERE id = %(id)s
                   AND (miro_status IS NULL OR miro_status = ''
                        OR (miro_status = 'CHECKED' AND %(mode)s <> 'CHECK'))
                RETURNING id""", {"id": invoice_id, "max": max_attempts, "mode": mode})
            ok = cur.fetchone() is not None
        self.conn.commit()
        return ok

    def finish(self, invoice_id: int, status: str, message: str = "", doc_number: str = "",
               selected_rows: str = "", detail: dict[str, Any] | None = None,
               write_invoice: bool = True, journal_number: str = "") -> None:
        """Store the result. write_invoice=False (CHECK mode): invoices table untouched,
        only a history row in audit_logs."""
        if status not in FINAL_STATUSES:
            raise ValueError(f"Unknown MIRO status {status}")
        with self._cur() as cur:
            if write_invoice:
                cur.execute("""
                    UPDATE invoices
                       SET miro_status = %s, miro_message = %s,
                           miro_doc_number = COALESCE(NULLIF(%s, ''), miro_doc_number),
                           miro_journal_number = COALESCE(NULLIF(%s, ''), miro_journal_number),
                           miro_selected_rows = COALESCE(NULLIF(%s, ''), miro_selected_rows),
                           miro_updated_at = NOW()
                     WHERE id = %s""", (status, message[:4000], doc_number, journal_number, selected_rows, invoice_id))
            cur.execute("""INSERT INTO audit_logs (invoice_id, action, detail, created_at)
                           VALUES (%s, %s, %s, NOW())""",
                        (invoice_id, (f"MIRO_{status}" if write_invoice else
                                      "MIRO_CHECK_" + ("OK" if status == "CHECKED" else status)),
                         json.dumps({"message": message, "doc_number": doc_number, "journal_number": journal_number,
                                     "selected_rows": selected_rows, **(detail or {})}, default=str)))
        self.conn.commit()

    def release_stale(self) -> int:
        """IN_PROGRESS left behind by a crashed run -> UNKNOWN (must be checked in SAP by a person)."""
        with self._cur() as cur:
            cur.execute("""UPDATE invoices SET miro_status = 'UNKNOWN',
                                  miro_message = 'Previous robot run stopped while processing - '
                                                 'check in SAP (MIR4 / MIR6) before re-running',
                                  miro_updated_at = NOW()
                            WHERE miro_status = 'IN_PROGRESS' RETURNING id""")
            n = len(cur.fetchall())
        self.conn.commit()
        return n

    def rollback(self) -> None:
        if self.conn is not None and not self.conn.closed:
            self.conn.rollback()

    @staticmethod
    def _clean(row: dict) -> dict:
        out = {}
        for k, v in row.items():
            if v is None:
                out[k] = ""
            elif hasattr(v, "is_finite"):            # Decimal
                out[k] = float(v)
            else:
                out[k] = v
        return out
