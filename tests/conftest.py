"""Shared by all tests. Keeps them away from your settings, key and database.

The database tests run on SQLite. They also run on PostgreSQL if TEST_DATABASE_URL points to
a database that is only used for this: the tests delete the app's data in it. As a safeguard,
the name of that database must contain "test".
"""

import os

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from database import db_manager as db
from modules import settings

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture(autouse=True)
def no_real_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ENV_FILE", tmp_path / "no.env")
    monkeypatch.setattr(settings, "_read_secret", lambda name: "")
    for name in ("GEMINI_API_KEY", "GEMINI_MODEL", "DATABASE_URL", "FINFLOW_DB_PATH", "FINFLOW_TIMEZONE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def path(tmp_path, monkeypatch):
    """An empty SQLite database, which is also the one in the settings."""
    database_path = tmp_path / "data" / "test.db"
    monkeypatch.setenv("FINFLOW_DB_PATH", str(database_path))
    db.initialize_database()
    return database_path


@pytest.fixture(params=["sqlite", "postgres"])
def database(request, tmp_path, monkeypatch):
    """An empty database of each kind."""
    if request.param == "sqlite":
        monkeypatch.setenv("FINFLOW_DB_PATH", str(tmp_path / "data" / "test.db"))
        db.initialize_database()
    else:
        request.getfixturevalue("postgres_url")
    return request.param


@pytest.fixture
def postgres_url(monkeypatch, tmp_path):
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    if "test" not in conninfo_to_dict(TEST_DATABASE_URL).get("dbname", ""):
        pytest.exit('Refusing to empty a database whose name does not contain "test".')
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS finflow CASCADE")
    db._prepared_urls.clear()
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    unused = tmp_path / "must-not-be-created.db"
    monkeypatch.setenv("FINFLOW_DB_PATH", str(unused))
    db.initialize_database()
    yield TEST_DATABASE_URL
    assert not unused.exists()
