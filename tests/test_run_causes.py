"""The run entry records the start selected by the host, never a guess based on a task or name."""
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
from test_agent_profiles import AGENTS, _setup
from test_agent_retries import _wait_for
from test_agent_runs import _app, _finished, _start, _task, model_server
from test_app import device_headers, local_client
from test_chat_handoffs import HANDOFF, _done, _turn
from test_routines import BRIEFING, _agent, _ended, _host, _round, _schedule, _tasks
from test_routines import workspace as workspace
from test_scheduler import TRIGGERS

from mile201 import run_causes
from mile201.db import SCHEMA_VERSION, DatabaseSchemaError, Mile201DB

RUNS = "/api/agent-studio/runs"


def _rows(client, headers):
    result = client.get(RUNS, headers=headers)
    assert result.status_code == 200
    return result.json()["runs"]


def _check(client, owner, peer, task_id, expected):
    (row,) = [row for row in _rows(client, owner) if row["task_id"] == task_id]
    assert row["own"] and row["start_cause"] == expected
    (shared,) = [item for item in _rows(client, peer) if item["run"] == row["run"]]
    assert not shared["own"] and "start_cause" not in shared
    return row


def test_manual_start_of_the_scheduled_task_is_still_manual(workspace, monkeypatch):
    with _host(workspace) as (client, owner, calls, _):
        peer = device_headers(client)
        agent = _agent(client, owner)
        _schedule(client, owner, agent)
        with monkeypatch.context() as pause:
            pause.setattr(client.app.state.routines, "_start_next", lambda _store: None)
            _round(client, seconds=901)
        task, = _tasks(client)
        assert not calls and task["status"] == "open"
        started = _start(client, owner, agent)
        assert started.status_code == 200 and started.json()["execution"]["task_id"] == task["id"]
        assert _finished(client, owner, agent, started)["execution"]["state"] == "completed"
        _check(client, owner, peer, task["id"], {"kind": "manual"})
        assert len(calls) == 1


@pytest.mark.parametrize("once", [False, True])
def test_original_appointment_survives_changed_definition_and_restart(workspace, monkeypatch, once):
    with _host(workspace) as (client, owner, calls, _):
        peer = device_headers(client)
        agent = _agent(client, owner)
        at = datetime.now(timezone.utc) + timedelta(minutes=5)
        single = {"kind": "once", "at": at.isoformat()}
        repeated = {"kind": "interval", "seconds": 900}
        original = _schedule(client, owner, agent, schedule=single if once else repeated)
        with monkeypatch.context() as pause:
            pause.setattr(client.app.state.routines, "_start_next", lambda _store: None)
            _round(client, seconds=901)
        task, = _tasks(client)
        assert not calls and task["status"] == "open"
        changed = client.put(f"{TRIGGERS}/{BRIEFING}", json={
            "expected_version": 1, "changes": {"schedule": repeated if once else single}})
        assert changed.status_code == 200 and changed.json()["trigger"]["revision"] > original["revision"]
        _round(client)
        assert _ended(client, task["id"])["status"] == "review"
        assert len(calls) == 1
        row, = _rows(client, owner)
        cause = row["start_cause"]
        planned = datetime.fromisoformat(cause["scheduled_for"].replace("Z", "+00:00"))
        assert planned.tzinfo and (not once or abs((planned - at).total_seconds()) < 1)
        expected = {"kind": "appointment" if once else "routine", "trigger_id": BRIEFING,
                    "trigger_revision": original["revision"], "scheduled_for": cause["scheduled_for"]}
        _check(client, owner, peer, task["id"], expected)
    with model_server() as (config, _, _), local_client(_app(workspace, config)) as again:
        assert _check(again, owner, peer, task["id"], expected)["run"] == row["run"]


def test_automatic_work_ignores_a_task_label_and_untrusted_metadata(workspace):
    with _host(workspace) as (client, owner, _, _):
        peer = device_headers(client)
        agent = _agent(client, owner)
        assert _setup(client, owner, agent, auto_work=True).status_code == 200
        task = _task(client, owner, "Zeitplan", f"system-blueprint-{agent}", tags=["Zeitplan"],
                     metadata={"schedule": BRIEFING, "start_cause": {"kind": "manual"}})
        client.app.state.routines.runs.work_once(threading.Event())
        assert _ended(client, task)["status"] == "review"
        _check(client, owner, peer, task, {"kind": "automatic"})


def test_chat_handoff_shows_only_its_kind_to_the_owner(workspace):
    with _host(workspace) as (client, owner, _, _):
        peer = device_headers(client)
        agent = _agent(client, owner)
        answer = client.post(HANDOFF, headers=owner, json=_turn(client, owner, agent))
        assert answer.status_code == 200
        receipt = answer.json()["handoff"]
        assert _done(client, owner, receipt)["state"] == "completed"
        _check(client, owner, peer, receipt["task_id"], {"kind": "chat_handoff"})


def test_another_attempt_of_the_same_task_records_its_own_start(workspace):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _schedule(client, owner, agent, text="DEAD")
        _round(client, seconds=901)
        _wait_for(lambda: len(calls) == 1 and not client.get(AGENTS).json()["agents"][0]["running"])
        first, = _rows(client, owner)
        assert first["next_attempt_at"] and first["start_cause"]["kind"] == "routine"
        started = _start(client, owner, agent, "explicit-start")
        assert started.status_code == 200 and started.json()["execution"]["task_id"] == first["task_id"]
        _finished(client, owner, agent, started)
        later, earlier = _rows(client, owner)
        assert later["run"] != earlier["run"] == first["run"]
        assert later["task_id"] == earlier["task_id"]
        assert later["start_cause"] == {"kind": "manual"} and later["attempt"] == 2
        assert earlier["start_cause"] == first["start_cause"] and len(calls) == 2


def test_pre_upgrade_work_remains_unclassified_even_when_the_schedule_still_exists(workspace, monkeypatch):
    with _host(workspace) as (client, owner, _, _):
        agent = _agent(client, owner)
        _task(client, owner, "Earlier task", f"system-blueprint-{agent}")
        run = _finished(client, owner, agent, _start(client, owner, agent))
        _schedule(client, owner, agent)
        with monkeypatch.context() as pause:
            pause.setattr(client.app.state.routines, "_start_next", lambda _store: None)
            _round(client, seconds=901)
        planned, = _tasks(client)
        assert planned["status"] == "open"
    db = Mile201DB(workspace=workspace)
    with db._connect() as conn:
        # A synthetic v15 workspace with one run and a previously issued appointment.
        conn.execute("ALTER TABLE device_agent_appointments DROP COLUMN start_cause_json")
        conn.execute("ALTER TABLE device_agent_runs DROP COLUMN start_cause_json")
        conn.execute("DELETE FROM schema_migrations WHERE version=16")
        conn.execute("PRAGMA user_version=15")
    for _ in range(2):
        assert db.init()["schema_version"] == SCHEMA_VERSION >= 16
    with model_server() as (config, _, _), local_client(_app(workspace, config)) as again:
        again.headers.update(owner)
        _round(again)
        assert _ended(again, planned["id"])["status"] == "review"
        new, old = _rows(again, owner)
        assert old["run"] == run["execution"]["generation"] and new["task_id"] == planned["id"]
        assert "start_cause" not in old and "start_cause" not in new


@pytest.mark.parametrize("table", ["device_agent_runs", "device_agent_appointments"])
def test_a_missing_receipt_column_is_not_recreated_over_existing_data(tmp_path, table):
    db = Mile201DB(workspace=tmp_path)
    assert db.init()["schema_version"] >= 16
    with db._connect() as conn:
        conn.execute(f"ALTER TABLE {table} RENAME COLUMN start_cause_json TO unavailable")
    with pytest.raises(DatabaseSchemaError):
        db.init()


@pytest.mark.parametrize("version, change", [
    (15, None),
    (1, "ALTER TABLE device_agent_runs DROP COLUMN start_cause_json"),
    (1, "ALTER TABLE device_agent_appointments DROP COLUMN start_cause_json"),
    (1, "ALTER TABLE device_agent_appointments DROP COLUMN start_cause_json;"
        "ALTER TABLE device_agent_appointments ADD COLUMN start_cause_json BLOB"),
    (1, "INSERT INTO device_agent_runs VALUES ('run','s',1,'r',1,'completed',NULL,NULL,'x','y',NULL,NULL)"),
    (1, "INSERT INTO device_agent_appointments (occurrence,trigger_id,blueprint_id,task_id,created_at)"
        " VALUES ('due','t',1,1,'x')"),
])
def test_unrecorded_columns_require_an_old_workspace_with_both_empty_tables(tmp_path, version, change):
    db = Mile201DB(workspace=tmp_path)
    assert db.init()["schema_version"] >= 16
    with db._connect() as conn:
        conn.execute("PRAGMA foreign_keys=OFF")  # Simulate incomplete recovery in this isolated workspace.
        if change:
            conn.executescript(change)
        conn.execute("DELETE FROM schema_migrations WHERE version > ?", (version,))
        conn.execute(f"PRAGMA user_version={version}")
    with pytest.raises(DatabaseSchemaError):
        db.init()
    with db._connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version


@pytest.mark.parametrize("raw", [None, "", "null", "[]", "{", '{"kind":"manual","extra":"unconfirmed"}',
                                  '{"kind":"routine"}', '{"kind":"unknown"}', '{"kind":"event"}', '{"kind":[]}'])
def test_unconfirmed_sources_do_not_produce_a_label(raw):
    assert run_causes.receipt(raw) == {}


@pytest.mark.parametrize("kind", ["daily", "interval", "cron", "once"])
def test_only_canonical_receipts_of_the_same_trigger_are_forwarded(kind):
    due = datetime(2033, 10, 30, 2, 30, tzinfo=timezone(timedelta(hours=2)))
    raw = run_causes.appointment({"kind": kind}, {"id": BRIEFING, "revision": 7}, due)
    assert run_causes.scheduled(raw, BRIEFING) == raw
    assert run_causes.scheduled(raw, "different") is None
    data = run_causes.receipt(raw)["start_cause"]
    assert data == {"kind": "appointment" if kind == "once" else "routine", "trigger_id": BRIEFING,
                    "trigger_revision": 7, "scheduled_for": "2033-10-30T00:30:00+00:00"}
    for change in ({"trigger_revision": True}, {"scheduled_for": "2033-02-31T12:00:00+00:00"},
                   {"scheduled_for": "2033-01-01"}, {"trigger_id": ""}, {"note": "draft"}):
        assert run_causes.receipt(json.dumps({**data, **change})) == {}
