"""Tests for the database and for processing with a saved history.

Every test uses its own temporary database, never the application's. Those with the
`database` fixture run on SQLite and, if it is available, on PostgreSQL.
"""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from test_reconciliation import LAPTOP, MONITOR, item, make_invoice, make_po

from database import db_manager as db
from modules import processing_service
from modules.processing_service import complete_run, load_outcome, record_failure, record_unreadable
from modules.schemas import ExtractionMetadata, ExtractionResult, Invoice, PurchaseOrder

FILES = {"invoice": "invoice.pdf", "purchase_order": "po.xlsx"}
APPROVED, REJECTED, REVIEW = "APPROVED", "REJECTED", "NEEDS MANUAL REVIEW"


def extraction(document):
    return ExtractionResult(document=document, metadata=ExtractionMetadata(
        extraction_status="success", source_document="a.pdf"))


def process(run_id=None, po=None, **invoice_changes):
    invoice, po = Invoice(**make_invoice(**invoice_changes)), PurchaseOrder(**(po or make_po()))
    return complete_run(run_id or db.new_run_id(), extraction(invoice), extraction(po), FILES)


def read(function, *args, **options):
    with db.get_connection() as connection:
        return function(connection, *args, **options)


def count(table):
    sql = f"SELECT COUNT(*) AS number FROM {table}"
    return read(lambda connection: connection.execute(sql).fetchone()["number"])


def run_record(run_id="RUN-A", **changes):
    values = {"processing_status": "FAILED", "processing_timestamp": datetime.now(timezone.utc)}
    return db.ProcessingRun(id=run_id, **(values | changes))


def save_at(run_id, when, **invoice_changes):
    """Save a completed run with a chosen time."""
    with db.get_connection(write=True) as connection:
        invoice_id = db.save_invoice(connection, Invoice(**make_invoice(**invoice_changes)))
        db.save_processing_run(connection, run_record(
            run_id, invoice_id=invoice_id, processing_status="COMPLETED",
            final_decision=APPROVED, processing_timestamp=when))


# --- Structure ----------------------------------------------------------------


def test_initialization_creates_tables_and_indexes_and_keeps_data(path):
    names = read(lambda connection: {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master")})
    assert {"invoices", "purchase_orders", "processing_runs"} <= names
    assert {"idx_invoices_number", "idx_invoices_gstin", "idx_orders_number",
            "idx_runs_decision", "idx_runs_timestamp"} <= names
    process()
    db.initialize_database()
    assert count("processing_runs") == 1


def test_a_file_that_is_not_ours_is_left_alone(tmp_path):
    other = tmp_path / "notes.db"
    other.write_bytes(b"my important notes" * 100)
    with pytest.raises(db.DatabaseError, match="not changed"):
        db.initialize_database(other)
    assert other.read_bytes() == b"my important notes" * 100
    newer = tmp_path / "newer.db"
    with db.get_connection(newer) as connection:
        connection.execute("PRAGMA user_version = 99")
    with pytest.raises(db.DatabaseError, match="newer version"):
        db.initialize_database(newer)


def test_path_is_configurable(monkeypatch, tmp_path):
    monkeypatch.setenv("FINFLOW_DB_PATH", "elsewhere/my.db")
    assert db.get_database_path() == db.PROJECT_FOLDER / "elsewhere/my.db"
    monkeypatch.setenv("FINFLOW_DB_PATH", str(tmp_path / "x.db"))
    assert db.get_database_path() == tmp_path / "x.db"


# --- Saving -------------------------------------------------------------------


def test_invoice_keeps_exact_amounts_and_missing_values(database):
    invoice = Invoice(**make_invoice(
        subtotal="0.10", tax_amount=Decimal("1E+1"), grand_total="99999999999999999.99",
        invoice_date=None))
    with db.get_connection(write=True) as connection:
        invoice_id = db.save_invoice(connection, invoice)
    row = read(db.get_invoice_by_id, invoice_id)
    assert (row["subtotal"], row["tax_amount"]) == ("0.10", "10")
    assert Decimal(row["grand_total"]) == Decimal("99999999999999999.99")
    assert row["invoice_date"] is None
    assert read(db.get_invoice_by_id, 999) is None


def test_purchase_order_is_restored_from_json(database):
    # 10% may be held as 1E+1, which must survive the round trip.
    line = item(*LAPTOP) | {"tax_rate": Decimal("1E+1"), "description": 'Laptop "ünï" ₹'}
    po = PurchaseOrder(**(make_po() | {"line_items": [line]}))
    with db.get_connection(write=True) as connection:
        db.save_purchase_order(connection, po)
        row = connection.execute("SELECT * FROM purchase_orders").fetchone()
    assert PurchaseOrder.model_validate_json(row["structured_data"]) == po
    assert row["total_amount"] == f"{po.grand_total:f}"


def test_a_run_is_restored_exactly(database):
    outcome = process(items=[("LAP-14", "Laptop 14 inch", "6", "53000"), MONITOR],
                      vendor_name="Other Traders")
    loaded = load_outcome(read(db.get_processing_run_by_id, outcome.run_id))
    assert outcome.report.discrepancies  # Both text and numbers are compared below.
    assert loaded == outcome
    assert read(db.get_processing_run_by_id, "RUN-NONE") is None


@pytest.mark.parametrize("changes", [
    {"invoice_id": 999}, {"purchase_order_id": 999}, {"previous_run_id": "RUN-NONE"},
    {"processing_status": "DONE"}, {"final_decision": APPROVED},
    {"processing_status": "COMPLETED"},
    {"processing_status": "INCOMPLETE", "final_decision": APPROVED}])
def test_inconsistent_runs_are_refused(database, changes):
    with pytest.raises(db.DatabaseError), db.get_connection(write=True) as connection:
        db.save_processing_run(connection, run_record(**changes))
    assert count("processing_runs") == 0


def test_a_run_id_is_saved_only_once_and_never_overwritten(database):
    first = process("RUN-1")
    second = process("RUN-1", invoice_number="INV-2")
    assert first.save_error is None and second.save_error
    assert count("processing_runs") == count("invoices") == 1
    assert read(db.get_processing_history)[0]["invoice_number"] == "INV-1"


def test_invalid_json_is_refused(database):
    with pytest.raises(ValueError), db.get_connection(write=True) as connection:
        db.save_processing_run(connection, run_record(extraction_data={"x": float("nan")}))
    with pytest.raises(db.DatabaseError), db.get_connection(write=True) as connection:
        connection.execute(
            "INSERT INTO processing_runs (id, processing_timestamp, processing_status, decision_data)"
            " VALUES ('X', 'now', 'FAILED', '{broken')")


def test_rollback_leaves_nothing_behind(database):
    with pytest.raises(RuntimeError), db.get_connection(write=True) as connection:
        db.save_invoice(connection, Invoice(**make_invoice()))
        raise RuntimeError
    assert count("invoices") == 0


def test_failure_while_saving_rolls_back_and_withholds_approval(path, monkeypatch):
    def broken(*_):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(processing_service, "save_processing_run", broken)
    outcome = process()
    assert outcome.save_error
    assert outcome.decision.final_decision == REVIEW
    assert count("invoices") == count("purchase_orders") == 0


def test_data_survives_reopening(path):
    run_id = process().run_id
    raw = sqlite3.connect(path)  # Without any of the application's code.
    try:
        assert raw.execute("SELECT id, final_decision FROM processing_runs").fetchall() == [
            (run_id, APPROVED)]
    finally:
        raw.close()


# --- Reading -------------------------------------------------------------------


def test_search_and_filters(database):
    process("RUN-1", invoice_number="INV-100")
    process("RUN-2", invoice_number="INV-200", vendor_name="Acme Traders")  # Review: other vendor.
    process("RUN-3", invoice_number="XYZ_1", purchase_order_number="PO-99")  # Rejected.
    record_failure("RUN-4", ["Gemini is unavailable."], FILES)

    def ids(**options):
        return {row["run_id"] for row in read(db.filter_processing_runs, **options)}

    assert ids() == {"RUN-1", "RUN-2", "RUN-3", "RUN-4"}
    assert ids(invoice_number="inv") == {"RUN-1", "RUN-2"}
    assert ids(vendor_name="acme") == {"RUN-2"}
    assert ids(final_decision=REJECTED) == {"RUN-3"}
    assert ids(processing_status="FAILED") == {"RUN-4"}
    assert ids(invoice_number="INV", final_decision=APPROVED) == {"RUN-1"}
    # Special characters are searched for literally and cannot alter the query.
    assert ids(invoice_number="_") == {"RUN-3"}
    assert ids(invoice_number="%") == ids(vendor_name="' OR 1=1 --") == set()
    assert [row["invoice_number"] for row in read(db.search_invoices, "acme")] == ["INV-200"]
    assert len(read(db.search_invoices, "INV")) == 2


def test_date_range_and_sorting(database):
    day = datetime(2026, 6, 10, tzinfo=timezone.utc)
    for number in (2, 0, 1):
        save_at(f"RUN-{number}", day + timedelta(days=number))

    def ids(**options):
        return [row["run_id"] for row in read(db.filter_processing_runs, **options)]

    assert ids() == ["RUN-2", "RUN-1", "RUN-0"]
    assert ids(newest_first=False) == ["RUN-0", "RUN-1", "RUN-2"]
    assert ids(start=day, end=day + timedelta(days=1)) == ["RUN-0"]
    # The same moment in another time zone: 05:30 in India is midnight UTC.
    india = timezone(timedelta(hours=5, minutes=30))
    assert ids(start=datetime(2026, 6, 12, 5, 30, tzinfo=india)) == ["RUN-2"]


def test_dashboard_statistics(database):
    empty = read(db.get_dashboard_statistics)
    assert set(empty.values()) == {0}
    process()
    process()  # The duplicate is rejected.
    record_unreadable(db.new_run_id(), ["Invoice: it is a scan."], FILES)
    record_failure(db.new_run_id(), ["Gemini is unavailable."], FILES)
    assert read(db.get_dashboard_statistics) == {
        "total_runs": 4, "processed": 3, "approved": 1, "rejected": 1, "needs_review": 1, "failed": 1}


# --- Duplicates against the saved history ----------------------------------------


def test_first_run_is_not_a_duplicate_of_itself_but_the_second_is(database):
    first, second = process(), process()
    assert first.decision.final_decision == APPROVED
    assert first.decision.duplicate_check_result.records_checked == 0
    assert second.decision.final_decision == REJECTED
    assert second.decision.duplicate_check_result.status == "CONFIRMED_DUPLICATE"
    # Both attempts are kept, and the second refers to the first.
    assert count("processing_runs") == count("invoices") == 2
    assert read(db.get_processing_run_by_id, second.run_id)["previous_run_id"] == first.run_id
    assert read(db.get_processing_run_by_id, first.run_id)["final_decision"] == APPROVED


def test_a_run_can_be_excluded_from_its_own_history(database):
    run_id = process().run_id
    [record] = read(db.get_historical_invoice_records)
    assert (record.processing_run_id, record.processing_status, record.final_decision) == (
        run_id, "COMPLETED", APPROVED)
    assert record.grand_total == Decimal("463740")
    assert read(db.get_historical_invoice_records, exclude_run_id=run_id) == []


def test_corrected_invoice_after_a_rejection_is_reviewed(database):
    rejected = process(purchase_order_number="PO-99")
    corrected = process()
    assert rejected.decision.final_decision == REJECTED
    assert corrected.decision.final_decision == REVIEW
    assert corrected.decision.duplicate_check_result.status == "RESUBMISSION"
    assert corrected.previous_run_id == rejected.run_id
    again = process()  # The latest earlier run is the one referenced.
    assert (again.decision.final_decision, again.previous_run_id) == (REVIEW, corrected.run_id)


def test_similar_invoice_is_only_a_possible_duplicate(database):
    process(invoice_number="INV-2026-0147")
    outcome = process(invoice_number="INV-2026-0148")
    assert outcome.decision.final_decision == REVIEW
    assert outcome.decision.duplicate_check_result.status == "POSSIBLE_DUPLICATE"


def test_vendor_name_is_used_when_there_is_no_gstin(database):
    po = make_po(vendor_gstin=None)
    process(po=po, vendor_gstin=None)
    outcome = process(po=po, vendor_gstin=None, vendor_name="NORTHWIND Demo Supplies Private Limited")
    assert outcome.decision.duplicate_check_result.status == "CONFIRMED_DUPLICATE"


def test_failed_attempts_are_saved_and_allow_a_retry(database):
    failed = record_failure(db.new_run_id(), ["Gemini is unavailable."], FILES)
    record_unreadable(db.new_run_id(), ["Invoice: it is a scan."], FILES)
    run = read(db.get_processing_run_by_id, failed.run_id)
    assert (run["processing_status"], run["final_decision"]) == ("FAILED", None)
    assert run["error_message"] == "Gemini is unavailable."
    assert run["extraction_data"]["source_files"] == FILES
    assert count("invoices") == 0  # No financial record was invented.
    assert process().decision.final_decision == APPROVED


def test_unfinished_run_with_a_known_number_is_referenced_by_the_retry(database):
    unfinished = extraction(Invoice(**make_invoice())).model_dump(mode="json")
    with db.get_connection(write=True) as connection:
        db.save_processing_run(connection, run_record(
            "RUN-X", extraction_data={"invoice": unfinished}))
    outcome = process()
    assert outcome.decision.final_decision == APPROVED
    assert outcome.previous_run_id == "RUN-X"


def test_incomplete_invoice_stays_out_of_the_invoice_table(database):
    outcome = process(grand_total=None)
    assert outcome.decision.final_decision == REVIEW
    assert count("invoices") == 0
    [row] = read(db.get_processing_history)
    assert (row["invoice_number"], row["vendor_name"]) == ("INV-1", "Northwind Demo Supplies Pvt Ltd")
    # It still counts as an earlier submission.
    assert process().decision.duplicate_check_result.status == "RESUBMISSION"


def test_simultaneous_submissions_are_approved_only_once(database):
    decisions = []
    threads = [threading.Thread(target=lambda: decisions.append(process().decision.final_decision))
               for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(decisions) == [APPROVED] + [REJECTED] * 4


def test_unusable_database_never_leads_to_an_approval(path, tmp_path):
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 100)
    invoice, po = Invoice(**make_invoice()), PurchaseOrder(**make_po())
    outcome = complete_run("RUN-1", extraction(invoice), extraction(po), FILES, broken)
    assert outcome.save_error
    assert outcome.decision.final_decision == REVIEW
    assert outcome.decision.duplicate_check_result.status == "INCONCLUSIVE"
