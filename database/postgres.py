"""Runs the queries of db_manager.py on PostgreSQL, for use on a server.

The queries are written once, for SQLite. to_postgres() translates the few things that
PostgreSQL writes differently. It only ever sees SQL from this project: values are always
passed separately, and psycopg quotes them.

The tables are in a schema of their own. On Supabase, tables in the "public" schema can be
reachable through its web API. As a second barrier, Row Level Security is switched on, which
blocks everyone except the owner of the tables, and that is this app.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.string import TextLoader

SCHEMA_VERSION = 1
LOCK_NUMBER = 702_601  # Any fixed number. It identifies this app's lock.

# The same columns and rules as the SQLite tables in db_manager.py.
TABLES = """
CREATE SCHEMA IF NOT EXISTS finflow;

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS invoices (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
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
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    po_number TEXT NOT NULL,
    vendor_name TEXT,
    vendor_gstin TEXT,
    po_date TEXT,
    currency TEXT,
    total_amount TEXT,
    structured_data JSON NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS processing_runs (
    id TEXT PRIMARY KEY,
    invoice_id BIGINT REFERENCES invoices (id),
    purchase_order_id BIGINT REFERENCES purchase_orders (id),
    previous_run_id TEXT REFERENCES processing_runs (id),
    -- COLLATE "C" sorts the times by character, whatever the server's language.
    processing_timestamp TEXT COLLATE "C" NOT NULL,
    processing_status TEXT NOT NULL
        CHECK (processing_status IN ('COMPLETED', 'INCOMPLETE', 'FAILED')),
    final_decision TEXT
        CHECK (final_decision IN ('APPROVED', 'REJECTED', 'NEEDS MANUAL REVIEW')),
    risk_level TEXT CHECK (risk_level IN ('LOW', 'MEDIUM', 'HIGH')),
    reconciliation_status TEXT,
    duplicate_status TEXT,
    extraction_data JSON,
    reconciliation_data JSON,
    decision_data JSON,
    error_message TEXT,
    CHECK ((processing_status = 'FAILED') = (final_decision IS NULL)),
    CHECK (processing_status = 'COMPLETED' OR final_decision IS DISTINCT FROM 'APPROVED')
);

CREATE INDEX IF NOT EXISTS idx_invoices_number ON invoices (invoice_number);
CREATE INDEX IF NOT EXISTS idx_invoices_gstin ON invoices (vendor_gstin);
CREATE INDEX IF NOT EXISTS idx_invoices_po ON invoices (po_number);
CREATE INDEX IF NOT EXISTS idx_orders_number ON purchase_orders (po_number);
CREATE INDEX IF NOT EXISTS idx_runs_decision ON processing_runs (final_decision);
CREATE INDEX IF NOT EXISTS idx_runs_timestamp ON processing_runs (processing_timestamp);
CREATE INDEX IF NOT EXISTS idx_runs_invoice ON processing_runs (invoice_id);

ALTER TABLE schema_version ENABLE ROW LEVEL SECURITY;
ALTER TABLE invoices ENABLE ROW LEVEL SECURITY;
ALTER TABLE purchase_orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE processing_runs ENABLE ROW LEVEL SECURITY;
"""


def to_postgres(sql: str) -> str:
    """Translate a query of this project from SQLite to PostgreSQL."""

    def json_path(match: re.Match) -> str:
        column, path = match.groups()
        return f"{column} #>> '{{{path.replace('.', ',')}}}'"

    sql = re.sub(r"json_extract\(([\w.]+),\s*'\$\.([\w.]+)'\)", json_path, sql)
    sql = sql.replace("json_each(?)", "json_array_elements_text(?::json)")
    sql = sql.replace(" LIKE ", " ILIKE ")  # SQLite's LIKE ignores upper and lower case.
    sql = re.sub(r"(?<!:):([a-z_]+)", r"%(\1)s", sql)
    return sql.replace("?", "%s")


class PostgresConnection:
    """Offers the one method of a SQLite connection that db_manager.py needs."""

    def __init__(self, connection: psycopg.Connection):
        self._connection = connection

    def execute(self, sql: str, values: tuple | dict | None = None) -> psycopg.Cursor:
        return self._connection.execute(to_postgres(sql), values)


@contextmanager
def open_connection(url: str, write: bool = False) -> Iterator[PostgresConnection]:
    """Open one transaction. It is saved at the end, or undone if anything goes wrong.

    With write=True only one transaction is let in at a time, like in SQLite, so the same
    invoice cannot be approved twice by two people at the same moment.
    """
    options = conninfo_to_dict(url)
    options.setdefault("sslmode", "require")  # Never send data or the password unencrypted.
    options.setdefault("connect_timeout", 10)
    # ClientCursor uses no prepared statements, which some connection poolers do not support.
    with psycopg.connect(
        **options, row_factory=dict_row, cursor_factory=psycopg.ClientCursor
    ) as connection:
        connection.adapters.register_loader("json", TextLoader)  # Text, as SQLite returns it.
        connection.execute("SET LOCAL search_path TO finflow; SET LOCAL lock_timeout TO '10s'")
        if write:
            connection.execute(f"SELECT pg_advisory_xact_lock({LOCK_NUMBER})")
        yield PostgresConnection(connection)


def create_tables(url: str) -> int:
    """Create whatever is missing and return the version of the tables. Keeps all data."""
    with open_connection(url, write=True) as connection:
        found = connection.execute("SELECT to_regclass('finflow.schema_version') AS name").fetchone()
        if found["name"] is None:
            connection.execute(TABLES)
            connection.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
        return connection.execute("SELECT version FROM schema_version").fetchone()["version"]
