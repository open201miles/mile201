"""Upgrade old run history without inventing dispatch or giving any agent new permissions."""

import sqlite3

import pytest
from test_agent_names import _eleven

from mile201.db import DatabaseSchemaError, Mile201DB


def _twelve(path):
    _eleven(path)
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            ALTER TABLE device_agent_profiles ADD COLUMN display_name TEXT;
            INSERT INTO schema_migrations VALUES (12,'device_agent_display_names','before');
            PRAGMA user_version=12;
        """)


def test_current_and_legacy_runs_upgrade_without_fabricated_receipts(tmp_path):
    path = tmp_path / "old.db"
    _twelve(path)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO device_agent_runs VALUES (?,?,?,?,?,?,?,?,?,?)", (
            "a" * 32, "s", 1, "id", 1, "completed", None, "preserved", "yesterday", "today"))
        original = conn.execute("SELECT * FROM device_agent_runs").fetchone()
    db = Mile201DB(path)
    db.init()
    db.init()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM device_agent_runs").fetchall() == [(*original, None, None)]
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 16


@pytest.mark.parametrize("change", ["assignment_json TEXT", "assignment_json BLOB"])
def test_unrecorded_assignment_column_is_never_used_as_confirmation(tmp_path, change):
    path = tmp_path / "bad.db"
    _twelve(path)
    with sqlite3.connect(path) as conn:
        conn.execute(f"ALTER TABLE device_agent_runs ADD COLUMN {change}")
    with pytest.raises(DatabaseSchemaError):
        Mile201DB(path).init()
