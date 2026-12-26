"""An agent's display name is not its role revision or authority."""
from __future__ import annotations

import sqlite3

import pytest
from test_agent_profiles import AGENTS, _grants, _setup
from test_agent_runs import _agent, _app, _finished, _start, _task, _task_now, model_server, workspace  # noqa: F401
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_upgrade import _schema_nine

from mile201.db import DatabaseSchemaError, Mile201DB


def rename(c, headers, agent, value, *, version=None, **changes):
    version = version or c.get(AGENTS, headers=headers).json()["configuration_version"]
    return c.post(f"/api/agents/system-blueprint-{agent}/display-name", headers=headers, json={
        "configuration_version": version, "display_name": value, **changes,
    })


def test_rename_keeps_authority_work_slots_and_a_unique_identity_through_restart(workspace):  # noqa: F811
    with model_server() as (config, requests, _):
        with local_client(_app(workspace, config)) as c:
            owner, other_device = device_headers(c), device_headers(c)
            c.headers.update(owner)
            first = _agent(c, owner, name="first", title="Nora")
            slot = f"system-blueprint-{first}"
            assert _grants(c, owner, first, allow_task_context=True).status_code == 200
            job = _task(c, owner, "Test the pending request", "Nora")
            before = c.get(AGENTS).json()
            old, = before["agents"]
            action = rename(c, owner, first, " Elif ")
            assert action.status_code == 200 and action.json()["name"] == "Elif"
            assert action.json()["slot_id"] == slot
            now, = c.get(AGENTS).json()["agents"]
            assert now["name"] == now["display_name"] == "Elif"
            assert now["allow_task_context"] is True and now["next_task"]["id"] == job
            for key in ("id", "blueprint_id", "blueprint_version", "memory_mode", "auto_work", "chat_slot_id"):
                assert now[key] == old[key]
            assert now["profile_version"] == old["profile_version"] + 1
            assert c.get(f"{BLUEPRINTS}/{first}").json()["title"] == "Nora"
            assert rename(c, owner, first, "late", version=before["configuration_version"]).status_code == 409
            assert rename(c, other_device, first, "peer").status_code == 404
            assert rename(c, owner, first, "Elif").json()["profile_version"] == now["profile_version"]
            assert _task_now(c, _task(c, owner, "Old label", "Nora"))["assignee_kind"] == "text"
            assert _task_now(c, _task(c, owner, "New label", "ELIF"))["assignee"] == slot
            second = _agent(c, owner, name="second", title="Elif")
            unclear = _task(c, owner, "Unclear", "elif")
            assert _task_now(c, unclear)["assignee_kind"] == "ambiguous"
            assert not requests
        with local_client(_app(workspace, config)) as c:
            c.headers.update(owner)
            agents = c.get(AGENTS).json()["agents"]
            assert [a["name"] for a in agents] == ["Elif", "Elif"]
            assert [a["allow_task_context"] for a in agents] == [True, False]
            assert _start(c, owner, second).status_code == 409
            done = _finished(c, owner, first, _start(c, owner, first))["execution"]
            assert done["task_id"] == job and done["state"] == "completed" and len(requests) == 1
            assert _task_now(c, unclear)["assignee_kind"] == "ambiguous"
            assert rename(c, owner, first, None).json()["name"] == "Nora"
            assert _task_now(c, unclear)["assignee_kind"] == "ambiguous"


def test_display_name_is_independent_of_grants_and_cannot_look_like_a_slot(workspace):  # noqa: F811
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as c:
        owner = device_headers(c)
        agent = _agent(c, owner, name="first", title="Nora")
        for value in (True, 1, [], {}, "  ", "x" * 161, "Line\nbreak", "SYSTEM-BLUEPRINT-3", "bad\u202ekey"):
            assert rename(c, owner, agent, value).status_code == 422
        assert rename(c, owner, agent, "Elif", auto_work=True).status_code == 422
        assert rename(c, owner, agent, "Käthe").status_code == 200
        assert _grants(c, owner, agent, allow_task_context=True).status_code == 200
        changed = _payload(name="first", title="Another role", persona_role="task_worker")
        assert c.post(BLUEPRINTS, headers=owner, json={**changed, "expected_version": 1}).status_code == 200
        assert _setup(c, owner, agent, expected=2).status_code == 200
        updated, = c.get(AGENTS, headers=owner).json()["agents"]
        assert updated["name"] == "Käthe" and not updated["allow_task_context"] and not calls
        assert rename(c, owner, agent, None).json()["name"] == "Another role"


def _eleven(path):
    _schema_nine(path)
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            ALTER TABLE device_agent_appointments ADD COLUMN blueprint_version INTEGER;
            ALTER TABLE tasks ADD COLUMN assignee_kind TEXT NOT NULL DEFAULT 'text';
            INSERT INTO schema_migrations VALUES (10,'appointment_role_versions','before');
            INSERT INTO schema_migrations VALUES (11,'stable_task_assignments','before');
            PRAGMA user_version=11;
        """)


def test_upgrade_preserves_profile_version_and_ignores_no_unrecorded_alias(tmp_path):
    path = tmp_path / "old.db"
    _eleven(path)
    with sqlite3.connect(path) as conn:
        original = conn.execute("SELECT * FROM device_agent_profiles").fetchall()
    db = Mile201DB(path)
    db.init()
    db.init()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM device_agent_profiles").fetchall() == [(*r, None) for r in original]
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 12
    other = tmp_path / "damaged.db"
    _eleven(other)
    with sqlite3.connect(other) as conn:
        conn.execute("ALTER TABLE device_agent_profiles ADD COLUMN display_name TEXT")
    with pytest.raises(DatabaseSchemaError):
        Mile201DB(other).init()
