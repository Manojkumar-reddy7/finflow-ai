"""Reads the configuration, both on your computer and on a server.

Each value is looked up in this order:
1. environment variables;
2. Streamlit secrets, which is where Streamlit Community Cloud keeps them;
3. the .env file, for local use.
"""

import os
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import streamlit as st
from dotenv import dotenv_values

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

# Never show or log the values of these, and do not pass them to other processes.
SECRET_NAMES = {"GEMINI_API_KEY", "DATABASE_URL"}


def read_setting(name: str) -> str:
    """Return a setting, or "" if it is not set. Read each time, so changes apply at once."""
    return (
        os.environ.get(name) or _read_secret(name) or dotenv_values(ENV_FILE).get(name) or ""
    ).strip()


def _read_secret(name: str) -> str:
    # Without this check, Streamlit raises an error when there is no secrets file.
    if not st.secrets.load_if_toml_exists():
        return ""
    return str(st.secrets.get(name, ""))


def apply_time_zone() -> None:
    """Use FINFLOW_TIMEZONE for dates, because a server's clock is usually set to UTC.

    This only works on Linux and macOS. Windows always uses the computer's own setting.
    """
    name = read_setting("FINFLOW_TIMEZONE")
    if not name or not hasattr(time, "tzset") or os.environ.get("TZ") == name:
        return
    try:
        ZoneInfo(name)
    except (KeyError, ValueError, OSError):  # Unknown, malformed, or the name of a folder.
        return
    os.environ["TZ"] = name
    time.tzset()
