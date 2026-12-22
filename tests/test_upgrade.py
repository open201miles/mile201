"""A workspace written by the published schema-3 host keeps its data after an update."""

import hashlib
import sqlite3
from contextlib import closing

from test_app import local_client

from mile201.app import create_app
from mile201.cli import main
from mile201.db import SCHEMA_VERSION, Mile201DB

# Frozen copy of the schema 3 that published hosts wrote. Do not regenerate it from the current code.
SCHEMA_3 = """
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open', priority TEXT NOT NULL DEFAULT 'normal', assignee TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]', metadata_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX idx_tasks_status ON tasks(status);
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', agent_id TEXT NOT NULL DEFAULT 'assistant',
    backend TEXT NOT NULL DEFAULT 'local', model TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'safe',
    status TEXT NOT NULL DEFAULT 'active', metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);
CREATE INDEX idx_messages_session_id ON messages(session_id, id);
CREATE TABLE modules (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'adapter', package_name TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'unavailable',
    capabilities_json TEXT NOT NULL DEFAULT '[]', detail_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL
);
CREATE TABLE kv_state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE gui_chat_turns (
    chat_id TEXT NOT NULL, sequence INTEGER NOT NULL, binding TEXT NOT NULL, prompt TEXT NOT NULL,
    answer TEXT NOT NULL, PRIMARY KEY (chat_id, sequence)
);
CREATE TABLE device_credentials (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT
);
CREATE TABLE device_pairings (digest TEXT PRIMARY KEY, expires_at INTEGER NOT NULL);
INSERT INTO schema_migrations VALUES (1, 'initial_core_schema', '2026-12-08'), (2, 'isolated_gui_chat_turns', '2026-12-08'),
    (3, 'local_device_auth', '2026-12-08');
PRAGMA user_version = 3;
"""
DEVICE = "a" * 32
STAMP = "2026-12-08T00:00:00+00:00"


def test_published_schema_3_workspace_keeps_task_device_chat_and_settings(tmp_path):
    path = tmp_path / "mile201.db"
    token = "m201d_" + "x" * 43
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(SCHEMA_3)
        conn.execute("INSERT INTO tasks (title, version, created_at, updated_at) VALUES ('Bestand', 4, ?, ?)", (STAMP, STAMP))
        conn.execute("INSERT INTO device_credentials VALUES (?, 'Altgerät', ?, ?, NULL)",
                     (DEVICE, hashlib.sha256(token.encode()).hexdigest(), STAMP))
        conn.execute("INSERT INTO gui_chat_turns VALUES (?, 1, 'binding', 'Frage', 'Antwort')", (f"device:{DEVICE}:gui-web",))
        conn.execute("INSERT INTO kv_state VALUES ('runtime.model', '\"own-model\"', ?)", (STAMP,))

    auth = {"Authorization": f"Bearer {token}"}
    for _start in range(2):  # The update itself and a later restart.
        with local_client(create_app(db_path=path)) as client:
            assert client.get("/api/device-auth/me", headers=auth).json()["id"] == DEVICE
            task, = client.get("/api/tasks", headers=auth).json()["tasks"]
            assert (task["id"], task["title"], task["version"]) == (1, "Bestand", 4)
            assert client.app.state.db.get_kv("runtime.model") == "own-model"
            assert client.app.state.db.health_check()["ok"]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT prompt, answer FROM gui_chat_turns").fetchall() == [("Frage", "Antwort")]


# Frozen copy of what schema 5 added to schema 3 (role blueprints and agent profiles).
SCHEMA_5 = SCHEMA_3.replace("PRAGMA user_version = 3;", """
CREATE TABLE device_blueprints (
    id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL REFERENCES device_credentials(id),
    name TEXT NOT NULL, version INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX idx_device_blueprints_name ON device_blueprints(device_id, name) WHERE deleted = 0;
CREATE TABLE device_blueprint_revisions (
    blueprint_id INTEGER NOT NULL REFERENCES device_blueprints(id), version INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL, recorded_at TEXT NOT NULL,
    restored_from_version INTEGER, PRIMARY KEY (blueprint_id, version)
);
CREATE TABLE device_agent_profiles (
    blueprint_id INTEGER PRIMARY KEY REFERENCES device_blueprints(id),
    profile_version INTEGER NOT NULL, blueprint_version INTEGER NOT NULL,
    backend TEXT NOT NULL, model TEXT NOT NULL, configured_at TEXT NOT NULL,
    FOREIGN KEY (blueprint_id, blueprint_version) REFERENCES device_blueprint_revisions(blueprint_id, version)
);
INSERT INTO schema_migrations VALUES (4, 'device_role_blueprints', '2026-12-10'), (5, 'device_agent_profiles', '2026-12-10');
PRAGMA user_version = 5;
""")


def test_published_schema_5_workspace_gets_the_run_table_and_keeps_its_agent(tmp_path):
    path = tmp_path / "mile201.db"
    token = "m201d_" + "y" * 43
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(SCHEMA_5)
        conn.execute("INSERT INTO device_credentials VALUES (?, 'Altgerät', ?, ?, NULL)",
                     (DEVICE, hashlib.sha256(token.encode()).hexdigest(), STAMP))
        conn.execute("INSERT INTO device_blueprints VALUES (7, ?, 'old-role', 1, 0)", (DEVICE,))
        conn.execute("INSERT INTO device_blueprint_revisions VALUES (7, 1, '{}', 'digest', ?, NULL)", (STAMP,))
        conn.execute("INSERT INTO device_agent_profiles VALUES (7, 1, 1, 'ollama', 'old-model', ?)", (STAMP,))
        conn.execute("INSERT INTO tasks (title, status, assignee, created_at, updated_at) VALUES ('Offen', 'in_progress', 'x', ?, ?)",
                     (STAMP, STAMP))
    for _start in range(2):
        with local_client(create_app(db_path=path)) as client:
            health = client.app.state.db.health_check()
            assert health["ok"] and health["schema_version"] == SCHEMA_VERSION
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT blueprint_id, model, auto_work FROM device_agent_profiles").fetchall() == [(7, "old-model", 0)]
        assert conn.execute("SELECT memory_mode, allow_task_context FROM device_agent_profiles").fetchall() == [("private", 0)]
        assert conn.execute("SELECT status FROM tasks").fetchall() == [("in_progress",)]  # No run owns it: left as it was.
        assert conn.execute("SELECT COUNT(*) FROM device_agent_runs").fetchone() == (0,)


def test_an_older_host_leaves_a_newer_database_alone(tmp_path, capsys):
    path = tmp_path / "mile201.db"
    Mile201DB(path).init()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.execute("DROP TABLE device_agent_appointments")  # As if the newer version had replaced it.
        conn.commit()
        before = list(conn.iterdump())
    for command in (["init"], ["serve", "--port", "0"]):
        assert main([*command, "--db", str(path)]) == 1
        assert "newer mile201" in capsys.readouterr().err
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
        assert list(conn.iterdump()) == before
