"""Stores processing runs in a database.

This is a local SQLite file, or PostgreSQL if DATABASE_URL is set. A file on a server such as
Streamlit Community Cloud can disappear at any restart, so use PostgreSQL there.

- Every run is a new record. Nothing here updates or deletes an earlier run.
- Values are always passed as parameters, never written into the SQL text.
- Money is stored as exact decimal text, because SQLite's REAL type is a float.
- Times are stored in UTC, in one fixed format that also sorts correctly.
"""

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import psycopg

from database import postgres
from modules.schemas import HistoricalInvoice, Invoice, PurchaseOrder
from modules.settings import read_setting

# An open database of either kind.
Connection = sqlite3.Connection | postgres.PostgresConnection

PROJECT_FOLDER = Path(__file__).resolve().parent.parent
DEFAULT_PATH = "database/finflow.db"
SCHEMA_VERSION = 1

TABLES = (
    """
    CREATE TABLE IF NOT EXISTS invoices (
        id INTEGER PRIMARY KEY,
        vendor_name TEXT,
        vendor_gstin TEXT,
        invoice_number TEXT NOT NULL,
        invoice_date TEXT,
        po_number TEXT,
        currency TEXT NOT NULL,
        subtotal TEXT,
        tax_amount TEXT,
        grand_total TEXT NOT NULL,
        created_at TEXT NOT NULL,
        CHECK (vendor_name IS NOT NULL OR vendor_gstin IS NOT NULL)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS purchase_orders (
        id INTEGER PRIMARY KEY,
        po_number TEXT NOT NULL,
        vendor_name TEXT,
        vendor_gstin TEXT,
        po_date TEXT,
        currency TEXT,
        total_amount TEXT,
        structured_data TEXT NOT NULL CHECK (json_valid(structured_data)),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS processing_runs (
        id TEXT PRIMARY KEY NOT NULL,
        invoice_id INTEGER REFERENCES invoices (id),
        purchase_order_id INTEGER REFERENCES purchase_orders (id),
        previous_run_id TEXT REFERENCES processing_runs (id),
        processing_timestamp TEXT NOT NULL,
        processing_status TEXT NOT NULL
            CHECK (processing_status IN ('COMPLETED', 'INCOMPLETE', 'FAILED')),
        final_decision TEXT
            CHECK (final_decision IN ('APPROVED', 'REJECTED', 'NEEDS MANUAL REVIEW')),
        risk_level TEXT CHECK (risk_level IN ('LOW', 'MEDIUM', 'HIGH')),
        reconciliation_status TEXT,
        duplicate_status TEXT,
        extraction_data TEXT CHECK (extraction_data IS NULL OR json_valid(extraction_data)),
        reconciliation_data TEXT
            CHECK (reconciliation_data IS NULL OR json_valid(reconciliation_data)),
        decision_data TEXT CHECK (decision_data IS NULL OR json_valid(decision_data)),
        error_message TEXT,
        -- A failed run has no decision. Every other run has one.
        CHECK ((processing_status = 'FAILED') = (final_decision IS NULL)),
        -- Only a completed run can approve an invoice.
        CHECK (processing_status = 'COMPLETED' OR final_decision IS NOT 'APPROVED')
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_invoices_number ON invoices (invoice_number)",
    "CREATE INDEX IF NOT EXISTS idx_invoices_gstin ON invoices (vendor_gstin)",
    "CREATE INDEX IF NOT EXISTS idx_invoices_po ON invoices (po_number)",
    "CREATE INDEX IF NOT EXISTS idx_orders_number ON purchase_orders (po_number)",
    "CREATE INDEX IF NOT EXISTS idx_runs_decision ON processing_runs (final_decision)",
    "CREATE INDEX IF NOT EXISTS idx_runs_timestamp ON processing_runs (processing_timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_runs_invoice ON processing_runs (invoice_id)",
)

# One row per run. If the invoice was too incomplete for the invoices table, what
# could be read is taken from the extraction data instead.
HISTORY_QUERY = """
    SELECT * FROM (
        SELECT
            runs.id AS run_id, runs.processing_timestamp, runs.processing_status,
            runs.final_decision, runs.risk_level, runs.duplicate_status, runs.previous_run_id,
            runs.error_message, runs.invoice_id, runs.reconciliation_status,
            COALESCE(invoices.invoice_number,
                json_extract(runs.extraction_data, '$.invoice.document.invoice_number'))
                AS invoice_number,
            COALESCE(invoices.vendor_name,
                json_extract(runs.extraction_data, '$.invoice.document.vendor_name'))
                AS vendor_name,
            COALESCE(invoices.vendor_gstin,
                json_extract(runs.extraction_data, '$.invoice.document.vendor_gstin'))
                AS vendor_gstin,
            COALESCE(invoices.invoice_date,
                json_extract(runs.extraction_data, '$.invoice.document.invoice_date'))
                AS invoice_date,
            COALESCE(invoices.currency,
                json_extract(runs.extraction_data, '$.invoice.document.currency')) AS currency,
            COALESCE(invoices.grand_total,
                json_extract(runs.extraction_data, '$.invoice.document.grand_total'))
                AS grand_total,
            COALESCE(invoices.po_number,
                json_extract(runs.extraction_data, '$.invoice.document.purchase_order_number'))
                AS po_number,
            COALESCE(invoices.subtotal,
                json_extract(runs.extraction_data, '$.invoice.document.subtotal')) AS subtotal,
            COALESCE(invoices.tax_amount,
                json_extract(runs.extraction_data, '$.invoice.document.tax_amount')) AS tax_amount
        FROM processing_runs AS runs
        LEFT JOIN invoices ON invoices.id = runs.invoice_id
    ) AS history
"""


class DatabaseError(Exception):
    """The database could not be used. The message is safe to show to the user."""


@dataclass
class ProcessingRun:
    """One processing attempt, ready to be saved. The *_data values are plain dictionaries."""

    id: str
    processing_status: str
    processing_timestamp: datetime
    invoice_id: int | None = None
    purchase_order_id: int | None = None
    previous_run_id: str | None = None
    final_decision: str | None = None
    risk_level: str | None = None
    reconciliation_status: str | None = None
    duplicate_status: str | None = None
    extraction_data: dict | None = None
    reconciliation_data: dict | None = None
    decision_data: dict | None = None
    error_message: str | None = None


def new_run_id() -> str:
    return f"RUN-{uuid.uuid4().hex[:12].upper()}"


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------


def get_database_path() -> Path:
    """Return the path of the SQLite file: FINFLOW_DB_PATH, or the default."""
    # An absolute path replaces the project folder.
    return PROJECT_FOLDER / (read_setting("FINFLOW_DB_PATH") or DEFAULT_PATH)


def get_database_url() -> str:
    """Return the address of the PostgreSQL database, or "" to use SQLite.

    It contains the password, so it must never be shown or logged.
    """
    return read_setting("DATABASE_URL")


@contextmanager
def get_connection(
    database_path: Path | str | None = None, write: bool = False
) -> Iterator[Connection]:
    """Open the database, and always close it again.

    A given path always means SQLite. Otherwise the settings decide.

    With write=True, everything inside the `with` block is one transaction: all of it
    is saved, or none of it if anything goes wrong. Only one writer is let in at a
    time, so what it reads cannot change before it saves.
    """
    url = "" if database_path else get_database_url()
    if url:
        # If PostgreSQL cannot be used, that is an error. Silently using a local file
        # instead would lose the data and miss duplicates.
        try:
            with postgres.open_connection(url, write) as connection:
                yield connection
        except psycopg.Error as error:
            # "from None", because the original message can contain the address.
            raise DatabaseError(_describe_postgres(error)) from None
        return

    path = Path(database_path) if database_path else get_database_path()
    connection = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: transactions start only where BEGIN is written.
        connection = sqlite3.connect(path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if write:
            connection.execute("BEGIN IMMEDIATE")
        yield connection
        if write:
            connection.execute("COMMIT")
    except (sqlite3.Error, OSError) as error:
        raise DatabaseError(_describe(error)) from error
    finally:
        if connection is not None:
            connection.close()  # This also undoes a transaction that was not committed.


def _describe(error: Exception) -> str:
    text = str(error).lower()
    if "locked" in text or "busy" in text:
        return "The database is busy. Please try again in a moment."
    if "not a database" in text or "malformed" in text:
        return "The database file is damaged or is not a FinFlow AI database. It was not changed."
    if isinstance(error, sqlite3.IntegrityError):
        return "The record was refused because it is incomplete, inconsistent or already saved."
    return "The database could not be opened or used."


def _describe_postgres(error: psycopg.Error) -> str:
    if isinstance(error, psycopg.errors.LockNotAvailable):
        return "The database is busy. Please try again in a moment."
    if isinstance(error, psycopg.IntegrityError):
        return "The record was refused because it is incomplete, inconsistent or already saved."
    if isinstance(error, psycopg.OperationalError):
        return "The database could not be reached. Check that it is running, and check DATABASE_URL."
    return "The database could not be used. Check DATABASE_URL."


_prepared_urls: set[str] = set()  # So that PostgreSQL is only prepared once per start.


def _initialize_postgres(url: str) -> None:
    if url in _prepared_urls:
        return
    try:
        version = postgres.create_tables(url)
    except psycopg.Error as error:
        raise DatabaseError(_describe_postgres(error)) from None
    if version > postgres.SCHEMA_VERSION:
        raise DatabaseError("The database was created by a newer version of FinFlow AI.")
    _prepared_urls.add(url)


def initialize_database(database_path: Path | str | None = None) -> None:
    """Create the database if needed. Existing data is never deleted or replaced."""
    if not database_path and (url := get_database_url()):
        return _initialize_postgres(url)
    with get_connection(database_path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    if version > SCHEMA_VERSION:
        raise DatabaseError("The database was created by a newer version of FinFlow AI.")
    with get_connection(database_path, write=True) as connection:
        for statement in TABLES:
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


# ---------------------------------------------------------------------------
# Saving. Call these inside get_connection(write=True).
# ---------------------------------------------------------------------------


def _money(value: Decimal | None) -> str | None:
    """Exact text such as "1180.50". Never scientific notation."""
    return None if value is None else f"{value:f}"


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("Timestamps need a time zone.")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _without_null_characters(value: object) -> object:
    """Remove the character with code 0, which PostgreSQL cannot store."""
    if isinstance(value, str):
        return value.replace("\0", "")
    if isinstance(value, dict):
        return {key: _without_null_characters(entry) for key, entry in value.items()}
    if isinstance(value, list):
        return [_without_null_characters(entry) for entry in value]
    return value


def _json(value: dict | None) -> str | None:
    """Convert to JSON. NaN is refused, because it is not valid JSON."""
    if value is None:
        return None
    return json.dumps(_without_null_characters(value), ensure_ascii=False, allow_nan=False)


def insert_row(connection: Connection, table: str, values: dict) -> int | None:
    """Add one row and return its id. Table and column names come from this project's code."""
    columns = ", ".join(values)
    places = ", ".join("?" * len(values))
    sql = f"INSERT INTO {table} ({columns}) VALUES ({places})"
    if isinstance(connection, sqlite3.Connection):
        return connection.execute(sql, tuple(values.values())).lastrowid
    return connection.execute(f"{sql} RETURNING id", tuple(values.values())).fetchone()["id"]


def can_save_invoice(invoice: Invoice) -> bool:
    """True if the invoice has what is needed to count as a real financial record."""
    has_vendor = invoice.vendor_name is not None or invoice.vendor_gstin is not None
    return has_vendor and None not in (
        invoice.invoice_number, invoice.currency, invoice.grand_total
    )


def save_invoice(connection: Connection, invoice: Invoice) -> int:
    """Add an invoice and return its id. Each run stores its own copy."""
    return insert_row(connection, "invoices", {
        "vendor_name": invoice.vendor_name,
        "vendor_gstin": invoice.vendor_gstin,
        "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date,
        "po_number": invoice.purchase_order_number,
        "currency": invoice.currency,
        "subtotal": _money(invoice.subtotal),
        "tax_amount": _money(invoice.tax_amount),
        "grand_total": _money(invoice.grand_total),
        "created_at": _timestamp(datetime.now(timezone.utc)),
    })


def save_purchase_order(connection: Connection, po: PurchaseOrder) -> int:
    """Add a purchase order, including its line items as JSON, and return its id."""
    return insert_row(connection, "purchase_orders", {
        "po_number": po.po_number,
        "vendor_name": po.vendor_name,
        "vendor_gstin": po.vendor_gstin,
        "po_date": po.po_date,
        "currency": po.currency,
        "total_amount": _money(po.grand_total),
        "structured_data": _json(po.model_dump(mode="json")),
        "created_at": _timestamp(datetime.now(timezone.utc)),
    })


def save_processing_run(connection: Connection, run: ProcessingRun) -> str:
    """Add a run and return its id. Saving the same id twice is refused."""
    insert_row(connection, "processing_runs", {
        "id": run.id,
        "invoice_id": run.invoice_id,
        "purchase_order_id": run.purchase_order_id,
        "previous_run_id": run.previous_run_id,
        "processing_timestamp": _timestamp(run.processing_timestamp),
        "processing_status": run.processing_status,
        "final_decision": run.final_decision,
        "risk_level": run.risk_level,
        "reconciliation_status": run.reconciliation_status,
        "duplicate_status": run.duplicate_status,
        "extraction_data": _json(run.extraction_data),
        "reconciliation_data": _json(run.reconciliation_data),
        "decision_data": _json(run.decision_data),
        "error_message": run.error_message,
    })
    return run.id


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _contains(text: str | None) -> str | None:
    """Build a LIKE pattern in which % and _ typed by the user are ordinary characters."""
    text = (text or "").strip()
    if not text:
        return None
    for character in ("\\", "%", "_"):
        text = text.replace(character, f"\\{character}")
    return f"%{text}%"


def filter_processing_runs(
    connection: Connection,
    invoice_number: str | None = None,
    vendor_name: str | None = None,
    final_decision: str | None = None,
    processing_status: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    newest_first: bool = True,
) -> list[dict]:
    """Return the runs that meet every given condition. `end` itself is not included."""
    order = "DESC" if newest_first else "ASC"  # One of two fixed words, never user input.
    rows = connection.execute(
        HISTORY_QUERY
        + f"""
        WHERE (:number IS NULL OR invoice_number LIKE :number ESCAPE '\\')
          AND (:vendor IS NULL OR vendor_name LIKE :vendor ESCAPE '\\')
          AND (:decision IS NULL OR final_decision = :decision)
          AND (:status IS NULL OR processing_status = :status)
          AND (:start IS NULL OR processing_timestamp >= :start)
          AND (:end IS NULL OR processing_timestamp < :end)
        ORDER BY processing_timestamp {order}, run_id
        """,
        {
            "number": _contains(invoice_number), "vendor": _contains(vendor_name),
            "decision": final_decision, "status": processing_status,
            "start": _timestamp(start) if start else None,
            "end": _timestamp(end) if end else None,
        },
    )
    return [dict(row) for row in rows]


def get_processing_history(connection: Connection, newest_first: bool = True) -> list[dict]:
    """Return every run."""
    return filter_processing_runs(connection, newest_first=newest_first)


def search_invoices(connection: Connection, text: str) -> list[dict]:
    """Return saved invoices whose number or vendor name contains the text, newest first."""
    rows = connection.execute(
        """
        SELECT * FROM invoices
        WHERE :text IS NULL OR invoice_number LIKE :text ESCAPE '\\'
           OR vendor_name LIKE :text ESCAPE '\\'
        ORDER BY id DESC
        """,
        {"text": _contains(text)},
    )
    return [dict(row) for row in rows]


def get_invoice_by_id(connection: Connection, invoice_id: int) -> dict | None:
    row = connection.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    return dict(row) if row else None


def get_processing_run_by_id(connection: Connection, run_id: str) -> dict | None:
    """Return a run with its JSON columns converted back to dictionaries."""
    row = connection.execute("SELECT * FROM processing_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    run = dict(row)
    for name in ("extraction_data", "reconciliation_data", "decision_data"):
        run[name] = json.loads(run[name]) if run[name] else None
    return run


def get_historical_invoice_records(
    connection: Connection, exclude_run_id: str | None = None
) -> list[HistoricalInvoice]:
    """Return earlier runs for the duplicate check, without the run being processed.

    Failed runs are included if an invoice number was read. The duplicate check never
    treats them as duplicates, but can point to them.
    """
    rows = connection.execute(
        HISTORY_QUERY
        + """
        WHERE invoice_number IS NOT NULL AND (:run IS NULL OR run_id <> :run)
        ORDER BY processing_timestamp DESC
        """,
        {"run": exclude_run_id},
    )
    return [
        HistoricalInvoice(
            processing_run_id=row["run_id"], processed_at=row["processing_timestamp"],
            processing_status=row["processing_status"], final_decision=row["final_decision"],
            vendor_name=row["vendor_name"], vendor_gstin=row["vendor_gstin"],
            invoice_number=row["invoice_number"], invoice_date=row["invoice_date"],
            currency=row["currency"], grand_total=row["grand_total"],
        )
        for row in rows
    ]


def get_dashboard_statistics(connection: Connection) -> dict[str, int]:
    """Count runs. `processed` covers every run with a decision, so the three add up to it."""
    row = connection.execute(
        """
        SELECT COUNT(*) AS total_runs,
               COUNT(final_decision) AS processed,
               COUNT(*) FILTER (WHERE final_decision = 'APPROVED') AS approved,
               COUNT(*) FILTER (WHERE final_decision = 'REJECTED') AS rejected,
               COUNT(*) FILTER (WHERE final_decision = 'NEEDS MANUAL REVIEW') AS needs_review,
               COUNT(*) FILTER (WHERE processing_status = 'FAILED') AS failed
        FROM processing_runs
        """
    ).fetchone()
    return dict(row)


def get_run_findings(connection: Connection) -> dict[str, dict[str, list]]:
    """Return what was found in each run: its differences, missing fields and triggered rules."""
    rows = connection.execute(
        """
        SELECT id,
               json_extract(reconciliation_data, '$.discrepancies') AS discrepancies,
               json_extract(reconciliation_data, '$.missing_fields') AS missing_fields,
               json_extract(decision_data, '$.triggered_rules') AS triggered_rules
        FROM processing_runs
        """
    )
    return {
        row["id"]: {
            name: json.loads(row[name] or "[]")
            for name in ("discrepancies", "missing_fields", "triggered_rules")
        }
        for row in rows
    }


def get_line_item_results(
    connection: Connection, run_ids: list[str]
) -> dict[str, dict[str, list]]:
    """Return the compared lines, and the lines of both documents, for the given runs."""
    rows = connection.execute(
        """
        SELECT id,
               json_extract(reconciliation_data, '$.line_item_comparisons') AS comparisons,
               json_extract(extraction_data, '$.invoice.document.line_items') AS invoice_lines,
               json_extract(extraction_data, '$.purchase_order.document.line_items') AS po_lines
        FROM processing_runs
        WHERE id IN (SELECT value FROM json_each(?))
        """,
        (json.dumps(run_ids),),  # One parameter, however many runs there are.
    )
    return {
        row["id"]: {
            name: json.loads(row[name] or "[]")
            for name in ("comparisons", "invoice_lines", "po_lines")
        }
        for row in rows
    }
