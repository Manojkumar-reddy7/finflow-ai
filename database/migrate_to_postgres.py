"""Copies the runs from the local SQLite database to the PostgreSQL database.

Run from the project folder, with DATABASE_URL set in .env:

    python -m database.migrate_to_postgres

The SQLite file is only read. Runs that are already in PostgreSQL are skipped, so it is
safe to run this again. Either everything is copied, or nothing.
"""

import sys
from pathlib import Path

from database.db_manager import (
    DatabaseError,
    get_connection,
    get_database_path,
    get_database_url,
    initialize_database,
    insert_row,
)


def migrate(sqlite_path: Path) -> tuple[int, int]:
    """Copy every run that is missing. Returns the numbers of copied and skipped runs."""
    initialize_database()
    copied = skipped = 0
    with get_connection(sqlite_path) as source, get_connection(write=True) as target:
        existing = {row["id"] for row in target.execute("SELECT id FROM processing_runs")}
        # Oldest first, because a run can refer to an earlier one.
        for row in source.execute("SELECT * FROM processing_runs ORDER BY processing_timestamp, rowid"):
            run = dict(row)
            if run["id"] in existing:
                skipped += 1
                continue
            for table, column in (("invoices", "invoice_id"), ("purchase_orders", "purchase_order_id")):
                if run[column] is None:
                    continue
                record = dict(
                    source.execute(f"SELECT * FROM {table} WHERE id = ?", (run[column],)).fetchone()
                )
                del record["id"]  # PostgreSQL gives it a new number.
                run[column] = insert_row(target, table, record)
            insert_row(target, "processing_runs", run)
            copied += 1
    return copied, skipped


def main() -> None:
    path = get_database_path()
    if not get_database_url():
        sys.exit("DATABASE_URL is not set. Add it to .env first.")
    if not path.exists():
        sys.exit(f"There is no SQLite database at {path}.")
    try:
        copied, skipped = migrate(path)
    except DatabaseError as error:
        sys.exit(f"Nothing was copied. {error}")
    print(f"Copied: {copied}. Already there: {skipped}. {path.name} was not changed.")


if __name__ == "__main__":
    main()
