"""Tests for running on a server: settings, PostgreSQL and moving the data there."""

import os
import re
import sqlite3
import time
from datetime import datetime

import psycopg
import pytest
from test_database import APPROVED, FILES, REVIEW, process, read

from database import db_manager as db
from database import postgres
from database.migrate_to_postgres import migrate
from modules import settings
from modules.analytics import calculate_metrics, load_runs
from modules.processing_service import load_outcome, record_failure
from modules.schemas import Invoice, clean_text

REAL_READ_SECRET = settings._read_secret  # Before conftest.py replaces it.
SECRET_URL = "postgresql://user:top-secret@127.0.0.1:1/finflow?connect_timeout=2"


# --- Settings ---------------------------------------------------------------------


def test_order_in_which_settings_are_read(monkeypatch, tmp_path):
    env_file = tmp_path / "test.env"
    monkeypatch.setattr(settings, "ENV_FILE", env_file)
    assert settings.read_setting("GEMINI_API_KEY") == ""
    env_file.write_text("GEMINI_API_KEY= from-file ")
    assert settings.read_setting("GEMINI_API_KEY") == "from-file"
    monkeypatch.setattr(settings, "_read_secret", {"GEMINI_API_KEY": "from-secrets"}.get)
    assert settings.read_setting("GEMINI_API_KEY") == "from-secrets"
    monkeypatch.setenv("GEMINI_API_KEY", "from-environment")
    assert settings.read_setting("GEMINI_API_KEY") == "from-environment"


def test_missing_secrets_file_is_not_an_error(monkeypatch):
    class Secrets(dict):
        load_if_toml_exists = lambda self: bool(self)  # noqa: E731

    read_secret = REAL_READ_SECRET
    monkeypatch.setattr(settings.st, "secrets", Secrets())
    assert read_secret("GEMINI_API_KEY") == ""
    monkeypatch.setattr(settings.st, "secrets", Secrets(GEMINI_API_KEY="cloud"))
    assert read_secret("GEMINI_API_KEY") == "cloud"
    assert read_secret("DATABASE_URL") == ""


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows uses the computer's time zone")
def test_time_zone_on_a_server(monkeypatch):
    moment = "2026-12-25T20:00:00.000000Z"  # Already the 26th in India.
    monkeypatch.setenv("TZ", "UTC")
    try:
        for name, day in (("../etc", 25), ("Not/AZone", 25), ("Asia/Kolkata", 26)):
            monkeypatch.setenv("FINFLOW_TIMEZONE", name)
            settings.apply_time_zone()
            assert datetime.fromisoformat(moment).astimezone().day == day
    finally:
        monkeypatch.undo()
        time.tzset()


# --- PostgreSQL without a server ----------------------------------------------------


def test_queries_are_translated():
    assert postgres.to_postgres("a = ? AND b LIKE :x ESCAPE '\\' AND :x IS NULL") == (
        "a = %s AND b ILIKE %(x)s ESCAPE '\\' AND %(x)s IS NULL")
    assert postgres.to_postgres("json_extract(runs.data,\n '$.a.b_c')") == "runs.data #>> '{a,b_c}'"
    assert postgres.to_postgres("SELECT value FROM json_each(?)") == (
        "SELECT value FROM json_array_elements_text(%s::json)")


def test_unreachable_database_never_approves_and_never_uses_sqlite(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("DATABASE_URL", SECRET_URL)
    monkeypatch.setenv("FINFLOW_DB_PATH", str(tmp_path / "x.db"))
    with pytest.raises(db.DatabaseError, match="could not be reached") as caught:
        db.initialize_database()
    assert caught.value.__cause__ is None
    outcome = process()
    assert outcome.decision.final_decision == REVIEW
    assert "could not be reached" in outcome.save_error
    assert "top-secret" not in str(caught.value) + outcome.save_error + caplog.text
    assert not (tmp_path / "x.db").exists()


@pytest.mark.parametrize("url", ["not a url top-secret", "postgresql://u:top-secret@h:port/x", "mysql://top-secret"])
def test_wrong_address_does_not_reveal_it(monkeypatch, url):
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(db.DatabaseError) as caught:
        db.initialize_database()
    assert "top-secret" not in str(caught.value)


@pytest.mark.parametrize("url, mode", [
    ("postgresql://u:p@h/x", "require"), ("postgresql://u:p@h/x?sslmode=verify-full", "verify-full")])
def test_connections_are_encrypted(monkeypatch, url, mode):
    seen = {}

    def connect(**options):
        seen.update(options)
        raise psycopg.OperationalError

    monkeypatch.setattr(postgres.psycopg, "connect", connect)
    with pytest.raises(psycopg.OperationalError), postgres.open_connection(url):
        pass
    assert seen["sslmode"] == mode


def test_null_characters_are_removed():
    assert clean_text("A\0B\0") == "AB"
    assert db._json({"a": ["x\0y", {"b": "\\u0000"}]}) == '{"a": ["xy", {"b": "\\\\u0000"}]}'


# --- With a PostgreSQL server ---------------------------------------------------------


def columns(connection, table):
    return connection.execute(f"SELECT * FROM {table}").fetchall()


def test_tables_are_private(postgres_url):
    with psycopg.connect(postgres_url) as connection:
        rows = connection.execute(
            """SELECT relname, relrowsecurity FROM pg_class
               WHERE relnamespace = 'finflow'::regnamespace AND relkind = 'r'""").fetchall()
        in_public = connection.execute(
            "SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public'").fetchone()
    assert dict(rows) == {
        "schema_version": True, "invoices": True, "purchase_orders": True, "processing_runs": True}
    assert in_public == (0,)


def test_postgres_keeps_data_when_prepared_again(postgres_url):
    process()
    db._prepared_urls.clear()  # As after a restart of the server.
    db.initialize_database()
    assert len(read(db.get_processing_history)) == 1


def test_postgres_and_sqlite_have_the_same_columns(postgres_url, tmp_path):
    db.initialize_database(tmp_path / "x.db")
    with sqlite3.connect(tmp_path / "x.db") as local, psycopg.connect(postgres_url) as server:
        for table in ("invoices", "purchase_orders", "processing_runs"):
            expected = [column[0] for column in local.execute(f"SELECT * FROM {table}").description]
            found = [column.name for column in server.execute(f"SELECT * FROM finflow.{table}").description]
            assert found == expected
    local.close()


def test_sqlite_runs_are_moved_completely(postgres_url, monkeypatch, tmp_path):
    source = tmp_path / "local.db"
    with monkeypatch.context() as local:
        local.delenv("DATABASE_URL")
        local.setenv("FINFLOW_DB_PATH", str(source))
        db.initialize_database()
        first, second = process(), process()
        process(invoice_number="B-777", grand_total=None)  # Has no row in the invoice table.
        record_failure(db.new_run_id(), ["Gemini is unavailable."], FILES)
        history, metrics = read(db.get_processing_history), calculate_metrics(read(load_runs))
    before = source.read_bytes()

    process(invoice_number="C-5555")  # The server already has other data.
    assert migrate(source) == (4, 0)
    assert migrate(source) == (0, 4)  # A second time changes nothing.
    assert source.read_bytes() == before

    moved = read(db.get_processing_history)
    assert len(moved) == 5
    for name in history[0].keys() - {"invoice_id"}:  # These are numbered again.
        assert {run["run_id"]: run[name] for run in history}.items() <= {
            run["run_id"]: run[name] for run in moved}.items(), name
    assert load_outcome(read(db.get_processing_run_by_id, second.run_id)) == second
    assert calculate_metrics(read(load_runs)).invoices == metrics.invoices + 1
    # Duplicates of moved invoices are recognised.
    again = process()
    assert again.decision.duplicate_check_result.status == "CONFIRMED_DUPLICATE"
    assert first.decision.final_decision == APPROVED


def test_migration_is_all_or_nothing(postgres_url, monkeypatch, tmp_path):
    source = tmp_path / "local.db"
    with monkeypatch.context() as local:
        local.delenv("DATABASE_URL")
        local.setenv("FINFLOW_DB_PATH", str(source))
        db.initialize_database()
        process()
        process()
    with sqlite3.connect(source) as connection:  # Damage the second run.
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute("UPDATE processing_runs SET risk_level = 'WRONG' WHERE final_decision = 'REJECTED'")
    connection.close()
    with pytest.raises(db.DatabaseError):
        migrate(source)
    assert read(db.get_processing_history) == []


def test_a_document_with_a_null_character_can_be_saved(postgres_url):
    outcome = process(vendor_name="Acme\0 Traders")
    assert outcome.save_error is None
    assert outcome.invoice.document == Invoice.model_validate(outcome.invoice.document.model_dump())
    assert read(db.get_processing_history)[0]["vendor_name"] == "Acme Traders"


# --- What is in the repository --------------------------------------------------------------


def test_no_secrets_in_the_project_files():
    patterns = re.compile(
        r"AIza[0-9A-Za-z_-]{30}|gh[pousr]_[0-9A-Za-z]{30}|github_pat_\w{30}|-----BEGIN [A-Z ]*PRIVATE KEY"
        r"|postgres(?:ql)?://[^\s:]+:(?!\[|top-secret|p@|PASSWORD@)[^\s@]+@")
    skipped = {".venv", ".git", "__pycache__", ".pytest_cache"}
    for folder, folders, files in os.walk(db.PROJECT_FOLDER):
        folders[:] = [name for name in folders if name not in skipped]
        for name in files:
            if name == ".env" or not name.endswith((".py", ".md", ".toml", ".txt", ".example", ".ini", ".json")):
                continue
            with open(os.path.join(folder, name), encoding="utf-8") as file:
                assert not patterns.search(file.read()), name
