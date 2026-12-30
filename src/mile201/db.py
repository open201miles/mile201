"""Slim SQLite state store (``mile201.db``) with WAL mode and versioned migrations."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from mile201 import chat_handoffs, task_leases
from mile201.task_identity import AgentDirectory, migrate_assignments

SCHEMA_VERSION = 16
_MIGRATIONS = {
    1: "initial_core_schema", 2: "isolated_gui_chat_turns", 3: "local_device_auth",
    4: "device_role_blueprints", 5: "device_agent_profiles", 6: "device_agent_runs",
    7: "device_agent_appointments", 8: "agent_auto_work", 9: "device_agent_permissions",
    10: "appointment_role_versions", 11: "stable_task_assignments", 12: "device_agent_display_names",
    13: "run_role_receipts", 14: "local_task_leases", 15: "chat_task_handoffs", 16: "run_start_causes",
}
_PENDING_TASK_CONTEXT = "device_agent_permissions_pending_task_context"
_PROFILE_COLUMNS = {"blueprint_id", "profile_version", "blueprint_version", "backend", "model", "configured_at"}
_APPOINTMENT_COLUMNS = {"occurrence", "trigger_id", "blueprint_id", "task_id", "created_at"}
TASK_DESCRIPTION_LIMIT = 20_000  # What the task API accepts.

VALID_TASK_STATUSES = ("open", "in_progress", "blocked", "review", "done", "cancelled")
VALID_TASK_PRIORITIES = ("low", "normal", "high", "critical")
VALID_MODES = ("safe", "full")
VALID_SESSION_STATUSES = ("active", "archived")
VALID_MESSAGE_ROLES = ("user", "assistant", "system", "tool")
VALID_FACKEL_PREFS = ("compute", "assistant", "ollama")

DEFAULT_KV_STATE: dict[str, Any] = {
    "runtime.backend": "local",
    "runtime.backend_cli": "",
    "runtime.model": "",
    "runtime.mode": "safe",
    "runtime.think": True,
    "runtime.max_tool_rounds": 12,
    "runtime.fackel_preference": "compute",
    "runtime.current_tool": "",
    "runtime.last_tools": [],
    "runtime.backends": {
        "local": {"label": "Local Fallback", "available": True, "kind": "local"},
        "ollama": {"label": "Ollama (127.0.0.1:11434)", "available": False, "kind": "local"},
        "201miles-chat": {"label": "201miles-chat Adapter", "available": False, "kind": "adapter"},
    },
    "runtime.models": [],
    "runtime.slots": {
        "assistant_primary": {"enabled": True, "mode": "safe", "model": "", "backend": "local"},
        "worker_background": {"enabled": False, "mode": "safe", "model": "", "backend": "local"},
        "voice_relay": {"enabled": False, "mode": "safe", "model": "", "backend": "local"},
    },
    "runtime.permissions": {
        "system_tools": True,
        "browser_control": True,
        "camera": False,
        "microphone": False,
        "screen_capture": True,
        "voice_tts": False,
        "speech_to_text": True,
        "smarthome_robotics": False,
        "ollama": True,
    },
    "runtime.talk_config": {
        "persona": "assistant",
        "operating_mode": "ptt",
        "primary_model": "",
        "fast_relay_model": "",
        "summon_policy": "knock",
    },
}

_SCHEMA_V1_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    priority TEXT NOT NULL DEFAULT 'normal',
    assignee TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT 'assistant',
    backend TEXT NOT NULL DEFAULT 'local',
    model TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'safe',
    status TEXT NOT NULL DEFAULT 'active',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session_id ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS modules (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'adapter',
    package_name TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'unavailable',
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    detail_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_SCHEMA_V2_SQL = """
CREATE TABLE IF NOT EXISTS gui_chat_turns (
    chat_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    binding TEXT NOT NULL,
    prompt TEXT NOT NULL,
    answer TEXT NOT NULL,
    PRIMARY KEY (chat_id, sequence)
)
"""

_SCHEMA_V3_SQL = (
    """CREATE TABLE IF NOT EXISTS device_credentials (
        id TEXT PRIMARY KEY, label TEXT NOT NULL, digest TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL, revoked_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS device_pairings (
        digest TEXT PRIMARY KEY, expires_at INTEGER NOT NULL
    )""",
)

_SCHEMA_V4_SQL = (
    """CREATE TABLE IF NOT EXISTS device_blueprints (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_id TEXT NOT NULL REFERENCES device_credentials(id),
        name TEXT NOT NULL, version INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_device_blueprints_name
        ON device_blueprints(device_id, name) WHERE deleted = 0""",
    """CREATE TABLE IF NOT EXISTS device_blueprint_revisions (
        blueprint_id INTEGER NOT NULL REFERENCES device_blueprints(id),
        version INTEGER NOT NULL, snapshot_json TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL,
        recorded_at TEXT NOT NULL, restored_from_version INTEGER,
        PRIMARY KEY (blueprint_id, version)
    )""",
)

_SCHEMA_V5_SQL = (
    """CREATE TABLE IF NOT EXISTS device_agent_profiles (
        blueprint_id INTEGER PRIMARY KEY REFERENCES device_blueprints(id),
        profile_version INTEGER NOT NULL, blueprint_version INTEGER NOT NULL,
        backend TEXT NOT NULL, model TEXT NOT NULL, configured_at TEXT NOT NULL,
        FOREIGN KEY (blueprint_id, blueprint_version) REFERENCES device_blueprint_revisions(blueprint_id, version)
    )""",
)

_SCHEMA_V6_SQL = (
    """CREATE TABLE IF NOT EXISTS device_agent_runs (
        generation TEXT PRIMARY KEY, service_instance TEXT NOT NULL,
        blueprint_id INTEGER NOT NULL REFERENCES device_blueprints(id), start_request_id TEXT NOT NULL,
        task_id INTEGER NOT NULL, state TEXT NOT NULL, error_code TEXT, result TEXT,
        started_at TEXT NOT NULL, finished_at TEXT, UNIQUE (blueprint_id, start_request_id)
    )""",
    # One run at a time per host: the local model serves one request.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_device_agent_runs_active ON device_agent_runs((1)) WHERE state = 'running'",
)

_SCHEMA_V7_SQL = (
    # The task each appointment of a schedule made. The key keeps a repeated appointment from making a second one.
    """CREATE TABLE IF NOT EXISTS device_agent_appointments (
        occurrence TEXT PRIMARY KEY, trigger_id TEXT NOT NULL,
        blueprint_id INTEGER NOT NULL REFERENCES device_blueprints(id),
        task_id INTEGER NOT NULL, created_at TEXT NOT NULL
    )""",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_db_path(workspace: Path | None = None) -> Path:
    """Resolve the default user-local ``mile201.db`` path."""
    if workspace is not None:
        return (Path(workspace).expanduser().resolve() / "state" / "mile201.db").resolve()
    env_path = os.environ.get("MILE201_DB_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return (Path.home() / ".mile201" / "mile201.db").resolve()


class TaskConflictError(RuntimeError):
    """Raised on optimistic CAS version mismatch while updating a task."""


class ValidationError(ValueError):
    """Raised when an invalid state or field value is passed to the store."""


def _loads_json(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "title": row["title"],
        "description": row["description"],
        "status": row["status"],
        "priority": row["priority"],
        "assignee": row["assignee"],
        "assignee_kind": row["assignee_kind"],
        "tags": _loads_json(row["tags_json"], []),
        "metadata": _loads_json(row["metadata_json"], {}),
        "version": int(row["version"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_session(row: sqlite3.Row, *, message_count: int | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": row["id"],
        "title": row["title"],
        "agent_id": row["agent_id"],
        "backend": row["backend"],
        "model": row["model"],
        "mode": row["mode"],
        "status": row["status"],
        "metadata": _loads_json(row["metadata_json"], {}),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if message_count is not None:
        item["message_count"] = int(message_count)
    return item


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "session_id": row["session_id"],
        "role": row["role"],
        "content": row["content"],
        "metadata": _loads_json(row["metadata_json"], {}),
        "created_at": row["created_at"],
    }


def _row_to_module(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "package_name": row["package_name"],
        "version": row["version"],
        "enabled": bool(row["enabled"]),
        "status": row["status"],
        "capabilities": _loads_json(row["capabilities_json"], []),
        "detail": _loads_json(row["detail_json"], {}),
        "updated_at": row["updated_at"],
    }


@dataclass(frozen=True)
class ModuleUpdate:
    module_id: str
    kind: str
    package_name: str
    version: str
    enabled: bool
    status: str
    capabilities: list[str] | None
    detail: dict[str, Any] | None


class DatabaseSchemaError(RuntimeError):
    """The host cannot safely open this database."""


class NewerDatabaseError(DatabaseSchemaError):
    """A newer mile201 has already changed this database."""


class Mile201DB:
    """Thread-safe SQLite store for mile201 core entities."""

    def __init__(self, db_path: Path | str | None = None, *, workspace: Path | None = None) -> None:
        self.path = default_db_path(workspace) if db_path is None else Path(db_path).expanduser().resolve()
        self._lock = threading.RLock()

    @contextmanager
    def _connect(self, *, timeout: float = 5.0) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=timeout)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _permission_state(self, conn: sqlite3.Connection) -> str:
        """Check the history and the actual columns together before accepting either grant."""
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        inconsistent = DatabaseSchemaError(
            f"{self.path} has an inconsistent agent permission migration. "
            "Check the database version or restore a consistent backup before starting mile201."
        )
        history = {}
        if version <= SCHEMA_VERSION and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone():
            ledger = {r["name"]: r["pk"] for r in conn.execute("PRAGMA table_xinfo(schema_migrations)")}
            if ledger != {"version": 1, "name": 0, "applied_at": 0}:
                raise inconsistent
            records = conn.execute("SELECT version, name FROM schema_migrations").fetchall()
            history = dict(records)
            if len(records) != len(history) or any(type(v) is not int for v in history):
                raise inconsistent
        found = max(version, max(history, default=0))
        if found > SCHEMA_VERSION:
            raise NewerDatabaseError(
                f"{self.path} was last used by a newer mile201 (schema {found}, this version knows {SCHEMA_VERSION}). "
                "Start the newer version or restore a backup from before the update. Nothing was changed."
            )
        if not task_leases.check_schema(conn, version):
            raise DatabaseSchemaError("Task lease schema is inconsistent. Check the installation before restarting.")
        if not chat_handoffs.check_schema(conn, version):
            raise DatabaseSchemaError("Chat handoff schema is inconsistent. Check the installation before restarting.")
        pending = history.get(9) == _PENDING_TASK_CONTEXT
        if pending:
            history[9] = _MIGRATIONS[9]  # Normalize this local copy only.
        if any(v not in _MIGRATIONS or _MIGRATIONS[v] != name for v, name in history.items()):
            raise inconsistent

        def columns(table: str) -> dict:
            return {row["name"]: (row["type"], row["notnull"], row["dflt_value"], row["hidden"])
                    for row in conn.execute(f"PRAGMA table_xinfo({table})")}

        address = columns("tasks").get("assignee_kind")
        if version >= 11 and address is None:
            raise inconsistent
        if address is not None:
            if address != ("TEXT", 1, "'text'", 0):
                raise inconsistent
            if version < 11 and (version >= 5 or conn.execute("SELECT 1 FROM tasks LIMIT 1").fetchone()):
                # The pre-profile host can retain empty tables. Never trust unrecorded assignments.
                raise inconsistent
        assignment = columns("device_agent_runs").get("assignment_json")
        if version >= 13 and assignment is None:
            raise inconsistent
        if assignment is not None:
            if assignment != ("TEXT", 0, None, 0):
                raise inconsistent
            if version < 13 and (version >= 6 or conn.execute("SELECT 1 FROM device_agent_runs LIMIT 1").fetchone()):
                raise inconsistent
        profiles = columns("device_agent_profiles")
        display = profiles.pop("display_name", None)
        if version >= 12 and display is None:
            raise inconsistent
        if display is not None:
            if display != ("TEXT", 0, None, 0):
                raise inconsistent
            if version < 12 and (version >= 5 or conn.execute("SELECT 1 FROM device_agent_profiles LIMIT 1").fetchone()):
                # A pre-profile workspace can retain an empty table, never an unrecorded alias.
                raise inconsistent
        appointments = columns("device_agent_appointments")
        start_columns = (appointments.pop("start_cause_json", None),
                         columns("device_agent_runs").get("start_cause_json"))
        if version >= 16 or any(column is not None for column in start_columns):
            if any(column != ("TEXT", 0, None, 0) for column in start_columns):
                raise inconsistent
            # A pre-profile workspace can retain both empty tables, never unrecorded receipts.
            if version < 16 and (version >= 5 or assignment is None
                                 or conn.execute("SELECT 1 FROM device_agent_runs LIMIT 1").fetchone()
                                 or conn.execute("SELECT 1 FROM device_agent_appointments LIMIT 1").fetchone()):
                raise inconsistent
        role_column = appointments.pop("blueprint_version", None)
        if role_column is not None and role_column != ("INTEGER", 0, None, 0):
            raise inconsistent
        complete = (
            profiles.keys() == _PROFILE_COLUMNS | {"auto_work", "memory_mode", "allow_task_context"}
            and appointments.keys() == _APPOINTMENT_COLUMNS | {"include_tasks"}
            and profiles["auto_work"] == ("INTEGER", 1, "0", 0)
            and profiles["memory_mode"] == ("TEXT", 1, "'none'", 0)
            and profiles["allow_task_context"] == appointments["include_tasks"] == ("INTEGER", 0, None, 0)
        )
        if version >= 9 or any(v >= 9 for v in history):
            expected = {v: name for v, name in _MIGRATIONS.items() if v <= version}
            if (version not in (9, 10, 11, 12, 13, 14, 15, 16) or history != expected or not complete
                    or (version >= 10) != (role_column is not None)):
                raise inconsistent
            if version >= 10 and conn.execute(
                """SELECT 1 FROM device_agent_appointments a WHERE a.blueprint_version IS NOT NULL AND
                   (a.blueprint_version < 1 OR NOT EXISTS (SELECT 1 FROM device_blueprint_revisions r
                    WHERE r.blueprint_id=a.blueprint_id AND r.version=a.blueprint_version)) LIMIT 1"""
            ).fetchone():
                raise inconsistent
            if pending:
                # The only state the first transaction can leave for the schedule check.
                if (conn.execute("SELECT 1 FROM device_agent_profiles WHERE memory_mode != 'private' "
                                 "OR allow_task_context IS NOT NULL LIMIT 1").fetchone()
                        or conn.execute("SELECT 1 FROM device_agent_appointments "
                                        "WHERE include_tasks IS NOT NULL LIMIT 1").fetchone()):
                    raise inconsistent
                return "pending"
            if conn.execute("""SELECT 1 FROM device_agent_profiles
                               WHERE memory_mode NOT IN ('none','private','shared','both')
                               OR allow_task_context NOT IN (0,1) LIMIT 1""").fetchone():
                raise inconsistent
            return "current"

        if role_column is not None or {"memory_mode", "allow_task_context"} & profiles.keys() or "include_tasks" in appointments:
            # Very old workspaces can retain empty tables. Never trust a partially applied grants migration.
            if (version >= 5 or not complete or conn.execute("SELECT 1 FROM device_agent_profiles LIMIT 1").fetchone()
                    or conn.execute("SELECT 1 FROM device_agent_appointments LIMIT 1").fetchone()):
                raise inconsistent
            return "unverified"
        if ((profiles and profiles.keys() - {"auto_work"} != _PROFILE_COLUMNS)
                or ("auto_work" in profiles and profiles["auto_work"] != ("INTEGER", 1, "0", 0))
                or (appointments and appointments.keys() != _APPOINTMENT_COLUMNS)):
            raise inconsistent
        # Schema 5 predates notes. Schema 6 spans releases with and without them.
        if (version in (7, 8) and history == {v: name for v, name in _MIGRATIONS.items() if v <= version}
                and profiles.keys() == _PROFILE_COLUMNS | ({"auto_work"} if version == 8 else set())
                and appointments.keys() == _APPOINTMENT_COLUMNS):
            return "legacy"
        return "unverified"

    def migrate_task_context(self, verified_opt_ins: Callable[[], set[str]]) -> None:
        """Read the scheduler outside the database lock. Commit decisions and completion together."""
        try:
            with self._lock, self._connect() as conn:
                conn.execute("BEGIN")
                if self._permission_state(conn) != "pending":
                    return
            allowed = verified_opt_ins()
            with self._lock, self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if self._permission_state(conn) != "pending":
                    return  # Another host already finished. Never override a subsequent revocation.
                rows = conn.execute("""SELECT p.blueprint_id FROM device_agent_profiles p
                                       JOIN device_blueprints b ON b.id=p.blueprint_id
                                       JOIN device_credentials d ON d.id=b.device_id
                                       WHERE b.deleted=0 AND d.revoked_at IS NULL""").fetchall()
                conn.execute("UPDATE device_agent_profiles SET allow_task_context=0")
                conn.executemany("UPDATE device_agent_profiles SET allow_task_context=1 WHERE blueprint_id=?",
                                 [(row[0],) for row in rows if f"system-blueprint-{row[0]}" in allowed])
                conn.execute("UPDATE schema_migrations SET name=? WHERE version=9", (_MIGRATIONS[9],))
        except sqlite3.Error as exc:
            raise DatabaseSchemaError("Task list permission migration interrupted. Restart mile201 to retry.") from exc

    def init(self) -> dict[str, Any]:
        """Create schema tables, enable WAL mode, record migration, and seed defaults."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN DEFERRED")
            self._permission_state(conn)  # Check a consistent snapshot before changing the journal mode.
            conn.commit()
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("BEGIN IMMEDIATE")
            state = self._permission_state(conn)
            # executescript would commit the open transaction before running the schema.
            for statement in _SCHEMA_V1_SQL.strip().rstrip(";").split(";"):
                conn.execute(statement)
            conn.execute(_SCHEMA_V2_SQL)
            conn.execute(task_leases.TABLE.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
            for statement in (*_SCHEMA_V3_SQL, *_SCHEMA_V4_SQL, *_SCHEMA_V5_SQL, *_SCHEMA_V6_SQL, *_SCHEMA_V7_SQL):
                conn.execute(statement)
            conn.execute(chat_handoffs.TABLE.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(device_agent_profiles)")}
            if "auto_work" not in columns:
                conn.execute("ALTER TABLE device_agent_profiles ADD COLUMN auto_work INTEGER NOT NULL DEFAULT 0")
            if "memory_mode" not in columns:
                conn.execute("""ALTER TABLE device_agent_profiles ADD COLUMN memory_mode TEXT NOT NULL DEFAULT 'none'
                                CHECK (memory_mode IN ('none','private','shared','both'))""")
            if "allow_task_context" not in columns:
                conn.execute("""ALTER TABLE device_agent_profiles ADD COLUMN allow_task_context INTEGER
                                CHECK (allow_task_context IN (0,1))""")
            if "display_name" not in columns:
                conn.execute("ALTER TABLE device_agent_profiles ADD COLUMN display_name TEXT")
            appointments = {row["name"] for row in conn.execute("PRAGMA table_info(device_agent_appointments)")}
            if "include_tasks" not in appointments:
                # NULL identifies old appointments whose descriptions may contain a generated task list.
                conn.execute("""ALTER TABLE device_agent_appointments ADD COLUMN include_tasks INTEGER
                                CHECK (include_tasks IN (0,1))""")
            if "blueprint_version" not in appointments:
                conn.execute("""ALTER TABLE device_agent_appointments ADD COLUMN blueprint_version INTEGER
                                CHECK (blueprint_version > 0)""")
                if state in ("legacy", "pending", "current"):
                    # A restore always creates a newer revision. Only revision 1 rules out a prior binding.
                    # Leave all other old tasks available for manual review, even on subsequent restarts.
                    conn.execute("""UPDATE device_agent_appointments SET blueprint_version=1 WHERE blueprint_id IN (
                                    SELECT p.blueprint_id FROM device_agent_profiles p JOIN device_blueprints b
                                    ON b.id=p.blueprint_id JOIN device_blueprint_revisions r
                                    ON r.blueprint_id=p.blueprint_id AND r.version=p.blueprint_version
                                    WHERE p.blueprint_version=1 AND b.deleted=0)""")
            if "assignee_kind" not in {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}:
                migrate_assignments(conn, _utc_now())
            if "assignment_json" not in {row["name"] for row in conn.execute("PRAGMA table_info(device_agent_runs)")}:
                conn.execute("ALTER TABLE device_agent_runs ADD COLUMN assignment_json TEXT")
            # NULL keeps pre-upgrade runs and pending appointments unclassified.
            if "start_cause_json" not in appointments:
                conn.execute("ALTER TABLE device_agent_appointments ADD COLUMN start_cause_json TEXT")
                conn.execute("ALTER TABLE device_agent_runs ADD COLUMN start_cause_json TEXT")
            migrations = _MIGRATIONS.copy()
            if state == "legacy" and conn.execute("SELECT 1 FROM device_agent_profiles LIMIT 1").fetchone():
                conn.execute("UPDATE device_agent_profiles SET memory_mode='private'")
                migrations[9] = _PENDING_TASK_CONTEXT
            elif state != "pending":
                # A NULL alone cannot prove a previous opt-in, even on a schema 9 restart.
                conn.execute("UPDATE device_agent_profiles SET memory_mode='none', allow_task_context=0 "
                             "WHERE allow_task_context IS NULL")
            now = _utc_now()
            conn.executemany(
                "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                [(version, name, now) for version, name in migrations.items()],
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            for key, value in DEFAULT_KV_STATE.items():
                conn.execute(
                    "INSERT OR IGNORE INTO kv_state (key, value_json, updated_at) VALUES (?, ?, ?)",
                    (key, json.dumps(value, ensure_ascii=False), now),
                )
            journal_row = conn.execute("PRAGMA journal_mode").fetchone()
            journal_mode = str(journal_row[0]).lower() if journal_row else "unknown"
        return {
            "db_path": str(self.path),
            "schema_version": SCHEMA_VERSION,
            "journal_mode": journal_mode,
        }

    def health_check(self) -> dict[str, Any]:
        """Verify database reachability, WAL mode, and expected core tables."""
        with self._lock, self._connect() as conn:
            conn.execute("SELECT 1").fetchone()
            journal_row = conn.execute("PRAGMA journal_mode").fetchone()
            version_row = conn.execute("PRAGMA user_version").fetchone()
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        expected = {
            "schema_migrations", "tasks", "sessions", "messages", "modules", "kv_state", "gui_chat_turns",
            "device_credentials", "device_pairings", "device_blueprints", "device_blueprint_revisions",
            "device_agent_profiles", "device_agent_runs", "task_leases", "gui_chat_handoffs",
        }
        missing = sorted(expected - tables)
        return {
            "ok": len(missing) == 0,
            "db_path": str(self.path),
            "journal_mode": str(journal_row[0]).lower() if journal_row else "unknown",
            "schema_version": int(version_row[0]) if version_row else 0,
            "tables": sorted(tables),
            "missing_tables": missing,
        }

    def counts(self, *, device_id: str | None = None) -> dict[str, int]:
        """Return lightweight row counts for core entities."""
        prefix = f"device:{device_id}:" if device_id else ""
        with self._lock, self._connect() as conn:
            return {
                "tasks": int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]),
                "tasks_open": int(
                    conn.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('open', 'in_progress')").fetchone()[0]
                ),
                "sessions": int(conn.execute(
                    "SELECT COUNT(*) FROM sessions WHERE substr(id, 1, ?) = ?", (len(prefix), prefix),
                ).fetchone()[0]),
                "messages": int(conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE substr(session_id, 1, ?) = ?", (len(prefix), prefix),
                ).fetchone()[0]),
                "modules": int(conn.execute("SELECT COUNT(*) FROM modules").fetchone()[0]),
                "kv_keys": int(conn.execute("SELECT COUNT(*) FROM kv_state").fetchone()[0]),
            }

    # ------------------------------------------------------------------
    # Tasks CRUD
    # ------------------------------------------------------------------
    def list_tasks(
        self,
        *,
        status: str | None = None,
        priority: str | None = None,
        personal: bool = False,
        lease_device: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_TASK_STATUSES:
            raise ValidationError(f"Unsupported task status: {status}")
        if priority is not None and priority not in VALID_TASK_PRIORITIES:
            raise ValidationError(f"Unsupported task priority: {priority}")
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if priority is not None:
            clauses.append("priority = ?")
            params.append(priority)
        if personal:
            clauses.append("assignee_kind = 'text' AND assignee = 'user'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN")
            rows = conn.execute(sql, params).fetchall()
            return self._task_views(conn, rows, lease_device)

    @staticmethod
    def _task_views(conn, rows, lease_device: str | None) -> list[dict[str, Any]]:
        # Tasks and their reservations must come from the same SQLite snapshot.
        tasks = [_row_to_task(row) for row in rows]
        if lease_device:
            task_leases.describe_tasks(conn, tasks, lease_device)
        return tasks

    def get_task(self, task_id: int, *, lease_device: str | None = None) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
            return self._task_views(conn, [row], lease_device)[0] if row is not None else None

    @staticmethod
    def _bind_assignee(conn, value: str, kind: str | None) -> tuple[str, str]:
        if kind == "text" or (not value and kind is None):
            return value, "text"
        try:
            return AgentDirectory(conn).bind(value, kind)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    def create_task(
        self,
        *,
        title: str,
        description: str = "",
        status: str = "open",
        priority: str = "normal",
        assignee: str = "",
        assignee_kind: str | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        lease_device: str | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.insert_task(conn, title=title, description=description, status=status, priority=priority,
                                   assignee=assignee, assignee_kind=assignee_kind, tags=tags, metadata=metadata)
            return self._task_views(conn, [row], lease_device)[0]

    def insert_task(
        self,
        conn: sqlite3.Connection,
        *,
        title: str,
        description: str = "",
        status: str = "open",
        priority: str = "normal",
        assignee: str = "",
        assignee_kind: str | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> sqlite3.Row:
        """Insert a task inside the caller's write transaction."""
        clean_title = title.strip()
        if not clean_title:
            raise ValidationError("Task title must not be empty.")
        if status not in VALID_TASK_STATUSES:
            raise ValidationError(f"Unsupported task status: {status}")
        if priority not in VALID_TASK_PRIORITIES:
            raise ValidationError(f"Unsupported task priority: {priority}")
        now = _utc_now()
        bound, kind = self._bind_assignee(conn, assignee.strip(), assignee_kind)
        cur = conn.execute(
            """
            INSERT INTO tasks (
                title, description, status, priority, assignee, assignee_kind,
                tags_json, metadata_json, version, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                clean_title,
                description,
                status,
                priority,
                bound,
                kind,
                json.dumps(list(tags or []), ensure_ascii=False),
                json.dumps(dict(metadata or {}), ensure_ascii=False),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone()
        assert row is not None
        return row

    def update_task(
        self,
        task_id: int,
        *,
        title: str | None = None,
        description: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        assignee: str | None = None,
        assignee_kind: str | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        expected_version: int | None = None,
        lease_device: str | None = None,
        lease_proof: tuple[str, int] | None = None,
        _connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        # A caller with a write transaction already holds SQLite's writer lock.
        with (self._lock if _connection is None else nullcontext()), (
            self._connect() if _connection is None else nullcontext(_connection)
        ) as conn:
            if _connection is None:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
            if row is None:
                return None
            current_version = int(row["version"])
            if expected_version is not None and int(expected_version) != current_version:
                raise TaskConflictError(
                    f"Task {task_id} version mismatch: expected {expected_version}, actual {current_version}."
                )
            next_title = row["title"] if title is None else title.strip()
            if not next_title:
                raise ValidationError("Task title must not be empty.")
            next_status = row["status"] if status is None else status
            if next_status not in VALID_TASK_STATUSES:
                raise ValidationError(f"Unsupported task status: {next_status}")
            next_priority = row["priority"] if priority is None else priority
            if next_priority not in VALID_TASK_PRIORITIES:
                raise ValidationError(f"Unsupported task priority: {next_priority}")
            next_desc = row["description"] if description is None else description
            if assignee_kind is not None and assignee is None:
                raise ValidationError("agent_assignment_target_required")
            next_assignee, next_kind = row["assignee"], row["assignee_kind"]
            if assignee is not None:
                label = assignee.strip()
                # Legacy editors echo labels. A spelling change cannot grant a task when a
                # formerly ambiguous name now has one owner or a label resembles an ID.
                if assignee_kind is not None or label.casefold() != next_assignee.strip().casefold():
                    next_assignee, next_kind = self._bind_assignee(conn, label, assignee_kind)
                elif next_kind != "agent":
                    next_assignee = label
            next_tags = row["tags_json"] if tags is None else json.dumps(list(tags), ensure_ascii=False)
            next_meta = row["metadata_json"] if metadata is None else json.dumps(dict(metadata), ensure_ascii=False)
            task_leases.protect_edit(
                conn, int(task_id), lease_device, lease_proof,
                handoff=next_kind == "agent" or next_status in ("done", "cancelled"),
            )
            now = _utc_now()
            conn.execute(
                """
                UPDATE tasks
                SET title = ?, description = ?, status = ?, priority = ?, assignee = ?, assignee_kind = ?,
                    tags_json = ?, metadata_json = ?, version = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_title,
                    next_desc,
                    next_status,
                    next_priority,
                    next_assignee,
                    next_kind,
                    next_tags,
                    next_meta,
                    current_version + 1,
                    now,
                    int(task_id),
                ),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
            assert updated is not None
            return self._task_views(conn, [updated], lease_device)[0]

    # ------------------------------------------------------------------
    # Sessions & Messages
    # ------------------------------------------------------------------
    def list_sessions(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
        device_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in VALID_SESSION_STATUSES:
            raise ValidationError(f"Unsupported session status: {status}")
        if device_id is None:
            where = "WHERE substr(s.id, 1, 7) != 'device:'"
            params: list[Any] = []
        else:
            prefix = f"device:{device_id}:"
            where = "WHERE substr(s.id, 1, ?) = ?"
            params = [len(prefix), prefix]
        if status is not None:
            where += " AND s.status = ?"
            params.append(status)
        params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
        sql = f"""
            SELECT s.*, COUNT(m.id) AS message_count
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id
            {where}
            GROUP BY s.id
            ORDER BY s.updated_at DESC
            LIMIT ? OFFSET ?
        """
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_session(row, message_count=row["message_count"]) for row in rows]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            return self._get_session(conn, session_id)

    @staticmethod
    def _get_session(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT s.*, COUNT(m.id) AS message_count
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id
            WHERE s.id = ?
            GROUP BY s.id
            """,
            (session_id,),
        ).fetchone()
        return _row_to_session(row, message_count=row["message_count"]) if row is not None else None

    def create_session(
        self,
        *,
        session_id: str | None = None,
        title: str = "",
        agent_id: str = "assistant",
        backend: str = "local",
        model: str = "",
        mode: str = "safe",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._create_session(
                conn,
                session_id=session_id,
                title=title,
                agent_id=agent_id,
                backend=backend,
                model=model,
                mode=mode,
                metadata=metadata,
            )

    @staticmethod
    def _create_session(
        conn: sqlite3.Connection,
        *,
        session_id: str | None,
        title: str = "",
        agent_id: str = "assistant",
        backend: str = "local",
        model: str = "",
        mode: str = "safe",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if mode not in VALID_MODES:
            raise ValidationError(f"Unsupported mode: {mode}")
        sid = (session_id or f"sess-{uuid.uuid4().hex[:12]}").strip()
        if not sid:
            raise ValidationError("Session id must not be empty.")
        now = _utc_now()
        existing = conn.execute("SELECT id FROM sessions WHERE id = ?", (sid,)).fetchone()
        if existing is not None:
            raise ValidationError(f"Session already exists: {sid}")
        conn.execute(
            """
            INSERT INTO sessions (
                id, title, agent_id, backend, model, mode, status,
                metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                sid,
                title.strip() or sid,
                agent_id.strip() or "assistant",
                backend.strip() or "local",
                model.strip(),
                mode,
                json.dumps(dict(metadata or {}), ensure_ascii=False),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        assert row is not None
        return _row_to_session(row, message_count=0)

    def ensure_session(self, session_id: str, **kwargs: Any) -> dict[str, Any]:
        sid = session_id.strip() if session_id else session_id
        with self._lock, self._connect() as conn:
            # Reserve the write transaction before looking up the session. Other
            # Mile201DB instances have their own process-local locks.
            conn.execute("BEGIN IMMEDIATE")
            existing = self._get_session(conn, sid)
            if existing is not None:
                return existing
            return self._create_session(conn, session_id=session_id, **kwargs)

    def append_message(
        self,
        session_id: str,
        *,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if role not in VALID_MESSAGE_ROLES:
            raise ValidationError(f"Unsupported message role: {role}")
        if not content.strip():
            raise ValidationError("Message content must not be empty.")
        now = _utc_now()
        with self._lock, self._connect() as conn:
            sess = conn.execute("SELECT id FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if sess is None:
                raise KeyError(f"Unknown session: {session_id}")
            cur = conn.execute(
                """
                INSERT INTO messages (session_id, role, content, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, role, content, json.dumps(dict(metadata or {}), ensure_ascii=False), now),
            )
            conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        assert row is not None
        return _row_to_message(row)

    def list_messages(self, session_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC LIMIT ?",
                (session_id, max(1, min(int(limit), 1000))),
            ).fetchall()
        return [_row_to_message(row) for row in rows]

    def read_gui_chat_turns(self, chat_id: str, *, limit: int) -> list[sqlite3.Row]:
        """Return recent private GUI turns in chronological order."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """SELECT sequence, binding, prompt, answer FROM gui_chat_turns
                   WHERE chat_id = ? ORDER BY sequence DESC LIMIT ?""",
                (chat_id, limit),
            ).fetchall()
        return rows[::-1]

    def list_gui_chats(
        self, *, prefix: str, slot: str, general: str, limit: int, offset: int,
    ) -> list[sqlite3.Row]:
        """Conversations of one slot in this device namespace. `general` is a chat ID without a slot that belongs to it."""
        with self._lock, self._connect() as conn:
            return conn.execute(
                """WITH conversations AS (
                       SELECT chat_id, COUNT(*) AS turn_count, MAX(rowid) AS last_turn
                       FROM gui_chat_turns
                       WHERE substr(chat_id, 1, length(?1 || ?2)) = ?1 || ?2 OR chat_id = ?1 || ?5
                       GROUP BY chat_id
                   )
                   SELECT substr(c.chat_id, length(?1) + 1) AS public_id,
                          substr(first.prompt, 1, 100) AS title, c.turn_count
                   FROM conversations AS c
                   JOIN gui_chat_turns AS first ON first.chat_id = c.chat_id AND first.sequence = 1
                   ORDER BY c.last_turn DESC LIMIT ?3 OFFSET ?4""",
                (prefix, f"slot:{slot}:", limit, offset, general),
            ).fetchall()

    def gui_chat_page(
        self, chat_id: str, *, limit: int, offset: int,
    ) -> list[sqlite3.Row] | None:
        """Read a newest-first page, or None when there is no such conversation."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN")
            if conn.execute("SELECT 1 FROM gui_chat_turns WHERE chat_id = ?", (chat_id,)).fetchone() is None:
                return None
            return conn.execute(
                f"""SELECT t.sequence, t.prompt, t.answer, {chat_handoffs.COLUMNS}
                    FROM gui_chat_turns t LEFT JOIN gui_chat_handoffs h USING(chat_id, sequence)
                    {chat_handoffs.JOINS}
                    WHERE t.chat_id = ? ORDER BY t.sequence DESC LIMIT ? OFFSET ?""",
                (chat_id, limit, offset),
            ).fetchall()

    def save_gui_chat_turn(self, chat_id: str, sequence: int, binding: str, prompt: str, answer: str) -> bool:
        """Atomically commit a completed turn if its conversation has not advanced."""
        with self._lock, self._connect() as conn:
            result = conn.execute(
                """INSERT INTO gui_chat_turns (chat_id, sequence, binding, prompt, answer)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(chat_id, sequence) DO NOTHING""",
                (chat_id, sequence, binding, prompt, answer),
            )
            return result.rowcount == 1

    def create_device_pairing(self, digest: str, *, now: int, expires_at: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM device_pairings WHERE expires_at <= ?", (now,))
            conn.execute("INSERT INTO device_pairings VALUES (?, ?)", (digest, expires_at))

    def enroll_device(self, pairing_digest: str, *, now: int, device_id: str, label: str, digest: str) -> bool:
        with self._lock, self._connect() as conn:
            claim = conn.execute(
                "DELETE FROM device_pairings WHERE digest = ? AND expires_at > ?", (pairing_digest, now),
            )
            if claim.rowcount != 1:
                return False
            conn.execute(
                "INSERT INTO device_credentials (id, label, digest, created_at) VALUES (?, ?, ?, ?)",
                (device_id, label, digest, _utc_now()),
            )
            return True

    def active_device(self, digest: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, label FROM device_credentials WHERE digest = ? AND revoked_at IS NULL", (digest,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, label, created_at, revoked_at FROM device_credentials ORDER BY created_at, id",
            ).fetchall()
        return [dict(row) for row in rows]

    def revoke_device(self, device_id: str) -> bool:
        with self._lock, self._connect() as conn:
            result = conn.execute(
                "UPDATE device_credentials SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (_utc_now(), device_id),
            )
            return result.rowcount == 1

    # ------------------------------------------------------------------
    # Modules & KV State
    # ------------------------------------------------------------------
    def upsert_module(
        self,
        *,
        module_id: str,
        kind: str = "adapter",
        package_name: str = "",
        version: str = "",
        enabled: bool = True,
        status: str = "unavailable",
        capabilities: list[str] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        update = ModuleUpdate(module_id, kind, package_name, version, enabled, status, capabilities, detail)
        return self.upsert_modules([update])[0]

    def upsert_modules(self, updates: list[ModuleUpdate]) -> list[dict[str, Any]]:
        """Publish one completed probe set atomically, retaining registry order."""
        if not updates:
            return []
        values = [
            (item.module_id, item.kind, item.package_name, item.version, int(bool(item.enabled)), item.status,
             json.dumps(list(item.capabilities or []), ensure_ascii=False),
             json.dumps(dict(item.detail or {}), ensure_ascii=False))
            for item in updates
        ]
        rows = []
        with self._lock, self._connect() as conn:
            now = _utc_now()
            for params in values:
                conn.execute(
                    """
                    INSERT INTO modules (
                        id, kind, package_name, version, enabled, status,
                        capabilities_json, detail_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        kind = excluded.kind,
                        package_name = excluded.package_name,
                        version = excluded.version,
                        enabled = excluded.enabled,
                        status = excluded.status,
                        capabilities_json = excluded.capabilities_json,
                        detail_json = excluded.detail_json,
                        updated_at = excluded.updated_at
                    """,
                    (*params, now),
                )
                row = conn.execute("SELECT * FROM modules WHERE id = ?", (params[0],)).fetchone()
                assert row is not None
                rows.append(_row_to_module(row))
        return rows

    def list_modules(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM modules ORDER BY id ASC").fetchall()
        return [_row_to_module(row) for row in rows]

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value_json FROM kv_state WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return _loads_json(row["value_json"], default)

    def set_kv(self, key: str, value: Any) -> Any:
        clean_key = key.strip()
        if not clean_key:
            raise ValidationError("KV key must not be empty.")
        now = _utc_now()
        encoded = json.dumps(value, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_state (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (clean_key, encoded, now),
            )
        return value

    def all_kv(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM kv_state ORDER BY key ASC").fetchall()
        return {row["key"]: _loads_json(row["value_json"], None) for row in rows}
