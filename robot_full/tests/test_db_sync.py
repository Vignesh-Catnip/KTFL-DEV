"""Robot <-> dashboard database contract against a real PostgreSQL (TEST_PG_*): which invoices are picked,
atomic claim (two robots), IN_PROGRESS semantics, crash recovery."""
import os, sys
from pathlib import Path
import psycopg, pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libraries"))
from miro.db import MiroDb  # noqa: E402

DSN = (f"host={os.environ.get('TEST_PG_HOST','127.0.0.1')} port={os.environ.get('TEST_PG_PORT','55432')} "
       f"dbname=miro_invoice user=appuser password={os.environ.get('TEST_PG_PASSWORD','testpw')}")
SCHEMA = """
DROP TABLE IF EXISTS audit_logs, invoice_lines, invoices CASCADE;
CREATE TABLE invoices (id SERIAL PRIMARY KEY, filename TEXT, vendor TEXT, invoice_number TEXT, invoice_date TEXT,
  po_number TEXT, grn_number TEXT, vendor_code TEXT, currency TEXT DEFAULT 'INR', subtotal FLOAT DEFAULT 0,
  tax FLOAT DEFAULT 0, total FLOAT DEFAULT 0, gst_tax_code TEXT, sap_tax_code TEXT, plant_code TEXT, hsn_sac TEXT,
  tax_code TEXT, business_place TEXT, status TEXT, miro_status TEXT, miro_attempts INT, miro_message TEXT,
  miro_doc_number TEXT, miro_selected_rows TEXT, miro_updated_at TIMESTAMPTZ);
CREATE TABLE invoice_lines (id SERIAL PRIMARY KEY, invoice_id INT REFERENCES invoices(id) ON DELETE CASCADE,
  item TEXT, quantity FLOAT, rate FLOAT, amount FLOAT, uom TEXT, source TEXT, hsn_sac TEXT, po_item TEXT);
CREATE TABLE audit_logs (id SERIAL PRIMARY KEY, invoice_id INT, action TEXT, detail JSON, created_at TIMESTAMPTZ DEFAULT NOW());
"""


@pytest.fixture
def db():
    try:
        c = psycopg.connect(DSN, autocommit=True)
    except Exception as e:
        pytest.skip(f"no PostgreSQL: {e}")
    c.execute(SCHEMA)
    d = MiroDb(DSN)
    d.connect()
    yield d, c
    d.close()
    c.close()


def add(c, po="5100000001", miro=None, att=0, status="MATCHED"):
    return c.execute("INSERT INTO invoices (invoice_number, po_number, status, miro_status, miro_attempts) "
                     "VALUES ('I', %s, %s, %s, %s) RETURNING id", (po, status, miro, att)).fetchone()[0]


def ids(rows):
    return sorted(r["id"] for r in rows)


def test_only_po_51_and_61_are_picked(db):
    d, c = db
    a, b = add(c, "5100000001"), add(c, "6100000001")
    add(c, "4500000001"); add(c, "8100000001"); add(c, ""); add(c, None)
    assert ids(d.pending_invoices("MATCHED", "POST", 3, 50)) == sorted([a, b])
    assert ids(d.pending_invoices("MATCHED", "CHECK", 3, 50)) == sorted([a, b])


def test_single_requeue_filter_still_obeys_po_series(db):
    d, c = db
    ok, bad = add(c, "5100000001"), add(c, "8100000001")
    assert ids(d.pending_invoices("MATCHED", "POST", 3, 50, invoice_id=ok)) == [ok]
    assert d.pending_invoices("MATCHED", "POST", 3, 50, invoice_id=bad) == []


def test_status_filters(db):
    d, c = db
    new, failed1, failed3 = add(c), add(c, miro="FAILED", att=1), add(c, miro="FAILED", att=3)
    for st in ("POSTED", "PARKED", "UNKNOWN", "IN_PROGRESS", "REVIEW"):
        add(c, miro=st)
    add(c, status="REVIEW")
    # a FAILED invoice is NOT picked up again by itself (its PDF is in exception/sap_error; only "Re-queue" clears the status)
    assert ids(d.pending_invoices("MATCHED", "POST", 3, 50)) == [new]
    assert d.claim(failed1, "POST", 3) is False and d.claim(failed3, "POST", 3) is False
    chk = add(c, miro="CHECKED")
    assert chk in ids(d.pending_invoices("MATCHED", "POST", 3, 50))                      # CHECKED -> real post
    assert chk in ids(d.pending_invoices("MATCHED", "CHECK", 3, 50))


def test_two_robots_cannot_claim_the_same_invoice(db):
    d, c = db
    i = add(c)
    d2 = MiroDb(DSN); d2.connect()
    try:
        assert [d.claim(i, "POST", 3), d2.claim(i, "POST", 3)].count(True) == 1
        assert c.execute("SELECT miro_status, miro_attempts FROM invoices WHERE id=%s", (i,)).fetchone() == ("IN_PROGRESS", 1)
        assert d.claim(i, "POST", 3) is False                      # already in progress
    finally:
        d2.close()


def test_claim_refuses_finished_invoices_and_check_never_writes(db):
    d, c = db
    for st in ("POSTED", "PARKED", "UNKNOWN", "IN_PROGRESS"):
        assert d.claim(add(c, miro=st), "POST", 3) is False
    i = add(c)
    assert d.claim(i, "CHECK", 3) is True
    assert c.execute("SELECT miro_status FROM invoices WHERE id=%s", (i,)).fetchone()[0] is None


def test_finish_and_crash_recovery(db):
    d, c = db
    i = add(c)
    d.claim(i, "POST", 3)
    d.finish(i, "POSTED", "ok", doc_number="5105600001")
    assert c.execute("SELECT miro_status, miro_doc_number FROM invoices WHERE id=%s", (i,)).fetchone() == ("POSTED", "5105600001")
    with pytest.raises(ValueError):
        d.finish(i, "WHATEVER")
    j, k = add(c, miro="IN_PROGRESS"), add(c, miro="FAILED")
    assert d.release_stale() == 1
    assert c.execute("SELECT miro_status FROM invoices WHERE id=%s", (j,)).fetchone()[0] == "UNKNOWN"
    assert c.execute("SELECT miro_status FROM invoices WHERE id=%s", (k,)).fetchone()[0] == "FAILED"


def test_database_down_mid_run_raises_and_reconnects(db):
    d, c = db
    add(c)
    d.conn.close()                                                  # connection dropped (DB restart / network)
    assert len(d.pending_invoices("MATCHED", "POST", 3, 50)) == 1   # _cur() reconnects by itself


def test_requeue_clears_status_and_invoice_is_picked_again(db):
    d, c = db
    i = add(c, miro="FAILED", att=1)
    assert d.pending_invoices("MATCHED", "POST", 3, 50) == []
    c.execute("UPDATE invoices SET miro_status = NULL WHERE id = %s", (i,))          # what the dashboard Re-queue does
    assert ids(d.pending_invoices("MATCHED", "POST", 3, 50)) == [i] and d.claim(i, "POST", 3) is True


def test_current_status(db):
    d, c = db
    i = add(c, miro="IN_PROGRESS")
    assert d.current_status(i) == "IN_PROGRESS" and d.current_status(999999) == ""


def test_doc_type_from_plant_master_when_invoice_has_none(db):
    d, c = db
    c.execute("DROP TABLE IF EXISTS doc_type_master")
    c.execute("CREATE TABLE doc_type_master (id SERIAL PRIMARY KEY, client TEXT, doc_type TEXT, description TEXT, plant_code TEXT)")
    c.execute("INSERT INTO doc_type_master (client,doc_type,description,plant_code) VALUES ('150','X3','Invoice - 2021','2021'),"
              "('150','X1','Invoice - A','2002'),('150','X2','Invoice - B','2002')")
    a = add(c, "5100000001"); c.execute("UPDATE invoices SET plant_code='2021' WHERE id=%s", (a,))
    b = add(c, "5100000002"); c.execute("UPDATE invoices SET plant_code='2002' WHERE id=%s", (b,))
    rows = {r["id"]: r for r in d.pending_invoices("MATCHED", "POST", 3, 50)}
    assert rows[a].get("doc_type") == "X3" and rows[a].get("doc_type_desc") == "Invoice - 2021"
    assert not rows[b].get("doc_type")                      # two doc types for the plant: not guessed
    c.execute("DROP TABLE doc_type_master")
