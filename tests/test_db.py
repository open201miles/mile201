"""Unit tests for mile201.db SQLite state layer."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from mile201.db import (
    SCHEMA_VERSION,
    Mile201DB,
    NewerDatabaseError,
    TaskConflictError,
    ValidationError,
    default_db_path,
)


def test_init_rechecks_schema_after_acquiring_the_write_transaction(tmp_path, monkeypatch):
    db = Mile201DB(tmp_path / "mile201.db")
    db.init()
    connect = db._connect
    newer = SCHEMA_VERSION + 1

    @contextmanager
    def racing_connect(**kwargs):
        with connect(**kwargs) as conn, sqlite3.connect(db.path, isolation_level=None) as other:
            class BeforeWrite:
                def execute(self, sql, *args):
                    if sql.startswith("BEGIN"):
                        other.execute(f"PRAGMA user_version = {newer}")
                    return conn.execute(sql, *args)

                def __getattr__(self, name):
                    return getattr(conn, name)

            yield BeforeWrite()

    monkeypatch.setattr(db, "_connect", racing_connect)
    with pytest.raises(NewerDatabaseError):
        db.init()
    with connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == newer


def test_db_init_wal_schema_and_defaults(tmp_path: Path) -> None:
    db = Mile201DB(tmp_path / "mile201.db")
    info = db.init()

    assert info["schema_version"] == SCHEMA_VERSION
    assert info["journal_mode"] == "wal"

    health = db.health_check()
    assert health["ok"] is True
    assert health["missing_tables"] == []
    assert set(health["tables"]) >= {"schema_migrations", "tasks", "sessions", "messages", "modules", "kv_state"}

    # Idempotent re-init preserves values
    db.set_kv("runtime.mode", "full")
    db.init()
    assert db.get_kv("runtime.mode") == "full"


def test_default_db_path_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MILE201_DB_PATH", raising=False)
    ws_path = default_db_path(tmp_path)
    assert ws_path == (tmp_path / "state" / "mile201.db").resolve()

    override = tmp_path / "custom.db"
    monkeypatch.setenv("MILE201_DB_PATH", str(override))
    assert default_db_path() == override.resolve()
    assert default_db_path(tmp_path) == ws_path


def test_tasks_crud_and_optimistic_locking(tmp_path: Path) -> None:
    db = Mile201DB(tmp_path / "mile201.db")
    db.init()

    created = db.create_task(
        title="Build milestone 1",
        description="Slim runtime host",
        priority="high",
        assignee="assistant",
        tags=["core", "api"],
        metadata={"milestone": 1},
    )
    assert created["id"] == 1
    assert created["version"] == 1
    assert created["status"] == "open"
    assert created["tags"] == ["core", "api"]

    updated = db.update_task(
        created["id"],
        status="in_progress",
        priority="critical",
        expected_version=1,
    )
    assert updated is not None
    assert updated["version"] == 2
    assert updated["status"] == "in_progress"
    assert updated["priority"] == "critical"

    with pytest.raises(TaskConflictError):
        db.update_task(created["id"], status="done", expected_version=1)

    with pytest.raises(ValidationError):
        db.create_task(title="   ")

    with pytest.raises(ValidationError):
        db.create_task(title="Bad status", status="nonexistent")

    assert len(db.list_tasks(status="in_progress")) == 1
    assert db.list_tasks(status="done") == []
    assert db.get_task(99999) is None


def test_sessions_messages_modules_and_kv(tmp_path: Path) -> None:
    db = Mile201DB(tmp_path / "mile201.db")
    db.init()

    sess = db.create_session(session_id="s-1", title="First session", mode="safe")
    assert sess["message_count"] == 0

    m1 = db.append_message("s-1", role="user", content="Hello runtime")
    m2 = db.append_message("s-1", role="assistant", content="Ready")
    assert m1["id"] < m2["id"]

    fetched = db.get_session("s-1")
    assert fetched is not None
    assert fetched["message_count"] == 2
    assert len(db.list_messages("s-1")) == 2

    with pytest.raises(KeyError):
        db.append_message("missing", role="user", content="Oops")

    mod = db.upsert_module(
        module_id="usmc",
        package_name="usmc",
        version="0.3.0",
        enabled=True,
        status="available",
        capabilities=["memory.curated"],
        detail={"role": "memory"},
    )
    assert mod["enabled"] is True
    assert mod["capabilities"] == ["memory.curated"]
    assert db.counts()["modules"] == 1
