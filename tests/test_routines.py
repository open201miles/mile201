import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from test_agent_profiles import AGENTS, _grants, _setup
from test_agent_runs import TASKS, _agent, _app, _model_busy, _task, _task_now, model_server
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_roles import _module
from test_scheduler import LIBRARY, STATUS, TRIGGERS, _draft
from test_upgrade import _legacy_agent

from mile201 import routines
from mile201.adapters import AdapterRegistry
from mile201.db import DatabaseSchemaError, Mile201DB
from mile201.scheduler import SchedulerConfiguration

pytest.importorskip("miles201_chat")
pytest.importorskip(LIBRARY)

BRIEFING = "morning-briefing"
OPEN = routines.Routines.open


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(routines.Routines, "open", lambda _self: None)  # The tests say when a round runs, and at what time.
    _module(tmp_path)
    return tmp_path


@contextmanager
def _host(workspace):
    with model_server() as (config, calls, release), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        yield client, owner, calls, release


def _schedule(client, headers, agent, *, text="Fasse den Tag zusammen.", identifier=BRIEFING, **changes):
    created = client.post(TRIGGERS, headers=headers, json=_draft(
        id=identifier, agent_id=f"system-blueprint-{agent}", executor="agent",
        **{"payload": {"title": "Morgenbriefing", "text": text}, **changes}))
    assert created.status_code == 201, created.text
    return created.json()["trigger"]


def _round(client, **later):
    client.app.state.routines.tick(datetime.now(timezone.utc) + timedelta(**later))


def _tasks(client, title="Morgenbriefing"):
    """The oldest first."""
    return [task for task in reversed(client.get(TASKS).json()["tasks"]) if task["title"].startswith(title)]


def _ended(client, task_id):
    for _ in range(200):
        task = _task_now(client, task_id)
        if task["status"] not in ("open", "in_progress"):
            return task
        time.sleep(0.05)
    raise AssertionError("the run did not end")


def _last(client, identifier=BRIEFING):
    return client.get(STATUS).json()["appointments"][identifier]["last"]


def _edit_role(client):
    edit = _payload(expected_version=1, persona_role="task_worker", persona_prompt="New role")
    edit.pop("module_role_origin")
    assert client.post(BLUEPRINTS, json=edit).json()["version"] == 2


def test_switching_roles_requires_pausing_the_actual_schedule(workspace):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _schedule(client, owner, agent)
        assert _setup(client, owner, agent).status_code == 200
        _edit_role(client)
        url = f"{TRIGGERS}/{BRIEFING}"
        assert client.put(url, json={"expected_version": 2, "changes": {"enabled": False}}).status_code == 409
        for execution in ({}, {"auto_work": False}, {"auto_work": True}):
            conflict = _setup(client, owner, agent, expected=2, **execution)
            assert conflict.status_code == 409 and conflict.json()["detail"] == "agent_schedule_active"
        assert _setup(client, device_headers(client), agent, expected=2).status_code == 404
        assert client.get(AGENTS).json()["agents"][0]["blueprint_version"] == 1
        _round(client, seconds=901)
        task, = _tasks(client)
        assert _ended(client, task["id"])["status"] == "review"
        assert len(calls) == 1 and "New role" not in str(calls)
        assert client.put(url, json={"expected_version": 1, "changes": {"enabled": False}}).status_code == 200
        assert _setup(client, owner, agent, expected=2).json()["auto_work"] is False
        _round(client, seconds=1801)
        assert len(_tasks(client)) == len(calls) == 1


def test_old_waiting_appointment_stays_manual_across_a_role_switch_and_restart(workspace, monkeypatch):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _schedule(client, owner, agent, payload={"title": "Morgenbriefing", "text": "Test", "include_tasks": True})
        service = client.app.state.routines
        with monkeypatch.context() as pause:
            pause.setattr(service, "_start_next", lambda _store: None)
            _round(client, seconds=901)
        old, = _tasks(client)
        assert old["status"] == "open" and not calls
        _edit_role(client)
        url = f"{TRIGGERS}/{BRIEFING}"
        assert client.put(url, json={"expected_version": 1, "changes": {"enabled": False}}).status_code == 200
        choice = _setup(client, owner, agent, expected=2, auto_work=True, permissions={"allow_task_context": True})
        assert choice.status_code == 200
        resume = {"expected_version": 2, "changes": {"enabled": True}}
        assert client.put(url, headers=device_headers(client), json=resume).status_code == 422

    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        client.headers.update(owner)
        service = client.app.state.routines
        assert client.put(url, json=resume).status_code == 200
        service.runs.work_once(service._closed)
        _round(client, seconds=902)
        assert _tasks(client) == [old] and not calls
        _round(client, seconds=1801)
        previous, current = _tasks(client)
        assert previous == old and _ended(client, current["id"])["status"] == "review"
        assert len(calls) == 1 and "New role" in str(calls)
        with service.runs.store.transaction() as conn:
            profile = service.runs.store.active_profile(conn, agent)
            run = {"task_id": old["id"], "blueprint_id": agent}
            assert service._scheduled_context(conn, run, profile, "Test") == ("Test", "")


def test_a_finished_once_schedule_does_not_prevent_switching_roles(workspace, monkeypatch):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        _schedule(client, owner, agent, schedule={"kind": "once", "at": at})
        _edit_role(client)
        assert _setup(client, owner, agent, expected=2).status_code == 409
        service = client.app.state.routines
        make_task, switches = service._make_task, []

        def while_reserved(payload, context):
            switches.append(_setup(client, owner, agent, expected=2).status_code)
            return make_task(payload, context)

        monkeypatch.setattr(service, "_make_task", while_reserved)
        _round(client, minutes=6)
        assert switches == [409]  # The scheduler marks the appointment exhausted before calling the host.
        task, = _tasks(client)
        assert _ended(client, task["id"])["status"] == "review"
        assert _setup(client, owner, agent, expected=2).status_code == 200
        _round(client, days=1)
        assert len(_tasks(client)) == len(calls) == 1


def test_schedule_writes_and_role_checks_share_the_host_writer_lock(workspace, monkeypatch):
    with _host(workspace) as (client, owner, _, _release):
        agent = _agent(client, owner)
        service = client.app.state.routines
        project, observed = service.scheduler._project, []

        def check_lock(store, operation, **options):
            if operation in ("create", "update") or operation == "list" and options.get("agent_id"):
                with service.db._connect(timeout=0) as other:
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        other.execute("BEGIN IMMEDIATE")
                observed.append(operation)
            return project(store, operation, **options)

        monkeypatch.setattr(service.scheduler, "_project", check_lock)
        _schedule(client, owner, agent)
        pause = {"expected_version": 1, "changes": {"enabled": False}}
        assert client.put(f"{TRIGGERS}/{BRIEFING}", json=pause).status_code == 200
        _edit_role(client)
        assert _setup(client, owner, agent, expected=2).status_code == 200
        assert observed == ["create", "update", "list"]


def test_pause_after_selection_prevents_the_claim(workspace, monkeypatch):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _schedule(client, owner, agent)
        runs = client.app.state.routines.runs
        claim = runs.start_task

        def pause_then_claim(*args):
            pause = {"expected_version": 1, "changes": {"enabled": False}}
            assert client.put(f"{TRIGGERS}/{BRIEFING}", json=pause).status_code == 200
            return claim(*args)

        monkeypatch.setattr(runs, "start_task", pause_then_claim)
        _round(client, seconds=901)
        task, = _tasks(client)
        assert task["status"] == "open" and not calls


def test_an_unreadable_schedule_store_blocks_only_the_role_switch(workspace, monkeypatch):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _schedule(client, owner, agent)
        scheduler = client.app.state.routines.scheduler
        monkeypatch.setattr(scheduler, "module_reason", "scheduler_module_unavailable")
        assert _setup(client, owner, agent).status_code == 200
        _edit_role(client)
        result = _setup(client, owner, agent, expected=2)
        assert result.status_code == 503 and result.json()["detail"] == "agent_schedule_check_unavailable"
        assert client.get(AGENTS).json()["agents"][0]["blueprint_version"] == 1 and not calls


def test_a_due_schedule_gives_its_agent_one_task_and_the_agent_works_on_it(workspace):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        assert _grants(client, owner, agent, allow_task_context=True).json()["memory_mode"] == "none"
        _task(client, owner, "Rechnung\nschreiben", "", priority="high")
        _task(client, owner, "Erledigt", "", status="done")
        _schedule(client, owner, agent, payload={"title": "Morgenbriefing", "text": "Fasse zusammen.", "include_tasks": True})
        status = client.get(STATUS).json()
        assert status["execution_enabled"] is True and status["supported_executors"] == ["noop", "agent"]
        assert status["appointments"][BRIEFING]["next_due_at"] and _last(client) is None

        _round(client)
        assert _tasks(client) == [] and calls == []  # Not due yet.

        for _ in range(3):  # A repeated round makes no second task.
            _round(client, seconds=901)
        task, = _tasks(client)
        done = _ended(client, task["id"])
        assert done["status"] == "review" and done["assignee"] == f"system-blueprint-{agent}" and len(calls) == 1
        assert "Offene Aufgaben" not in done["description"] and "Rechnung" not in done["description"]
        assert done["metadata"]["agent_run"]["result_available"] is True
        prompt = calls[0]["messages"][-1]["content"]
        assert "Fasse zusammen." in prompt and "Heute ist " in prompt and "Erledigt" not in prompt
        assert "Offene Aufgaben (1):\n- Rechnung schreiben (Priorität hoch, offen, seit " in prompt
        last = _last(client)
        assert (last["task_id"], last["task_status"], last["reason_code"]) == (task["id"], "review", None)

        _round(client, seconds=1801)
        assert len(_tasks(client)) == 2
        _ended(client, _tasks(client)[1]["id"])
        assert "Offene Aufgaben (1):" in calls[1]["messages"][-1]["content"]  # Earlier results are not fed back.


@pytest.mark.parametrize("schedule", [
    {"kind": "daily", "time": "07:00", "timezone": "Europe/Berlin"},
    {"kind": "cron", "expression": "0 7 * * *", "timezone": "Europe/Berlin"},
    {"kind": "interval", "seconds": 3600},
])
def test_only_the_last_of_several_missed_appointments_is_made_up_for(workspace, schedule):
    with _host(workspace) as (client, owner, _, _release):
        _schedule(client, owner, _agent(client, owner), schedule=schedule)
        _round(client, days=5)
        task, = _tasks(client)
        _ended(client, task["id"])
        assert _last(client)["task_id"] == task["id"]


def test_a_once_schedule_runs_once_and_survives_a_busy_host(workspace):
    with _host(workspace) as (client, owner, calls, release):
        first = _agent(client, owner)
        second = _agent(client, owner, name="second-role", title="Second")
        at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        for identifier, agent in (("a", first), ("b", second)):
            _schedule(client, owner, agent, identifier=identifier, schedule={"kind": "once", "at": at},
                      payload={"title": f"Auftrag {identifier}", "text": "HANG"})
        _round(client, minutes=6)
        _model_busy(calls, 1)
        hanging, waiting = sorted(_tasks(client, "Auftrag"), key=lambda task: task["status"])
        assert (hanging["status"], waiting["status"]) == ("in_progress", "open")  # One agent at a time.
        release.set()
        _ended(client, hanging["id"])
        _round(client, minutes=7)
        _ended(client, waiting["id"])
        _round(client, days=3)
        assert len(_tasks(client, "Auftrag")) == 2
        assert client.get(STATUS).json()["appointments"]["a"]["next_due_at"] is None


def test_an_appointment_is_skipped_while_the_task_before_it_is_unfinished(workspace):
    with _host(workspace) as (client, owner, calls, release):
        _schedule(client, owner, _agent(client, owner), text="HANG")
        _round(client, seconds=901)
        _model_busy(calls, 1)
        _round(client, seconds=1801)
        task, = _tasks(client)
        assert _last(client)["reason_code"] == "previous_task_unfinished"
        release.set()
        _ended(client, task["id"])
        _round(client, seconds=2701)
        assert len(_tasks(client)) == 2


def test_a_stopped_run_is_not_repeated_and_does_not_hold_up_the_next_appointment(workspace):
    with _host(workspace) as (client, owner, calls, release):
        agent = _agent(client, owner)
        _schedule(client, owner, agent, text="HANG")
        _round(client, seconds=901)
        _model_busy(calls, 1)
        listed, = client.get("/api/system/core-agents").json()["agents"]
        assert client.post(f"{BLUEPRINTS}/{agent}/runs/{listed['last_run']['generation']}/stop").status_code == 200
        _round(client, seconds=902)
        task, = _tasks(client)
        assert task["status"] == "open" and len(calls) == 1
        release.set()
        _round(client, seconds=1801)
        assert len(_tasks(client)) == 2


def test_a_retry_of_the_same_appointment_finds_the_task_it_made(workspace, monkeypatch):
    with _host(workspace) as (client, owner, _, _release):
        _schedule(client, owner, _agent(client, owner))
        runner = client.app.state.routines
        store = type(runner.scheduler.store())
        finish, broken = store.finish_run, []

        def fail_once(self, *args, **fields):
            if not broken:
                broken.append(True)
                raise sqlite3.OperationalError("the host dies here")
            return finish(self, *args, **fields)

        monkeypatch.setattr(store, "finish_run", fail_once)
        with pytest.raises(sqlite3.OperationalError):
            _round(client, seconds=901)
        made, = _tasks(client)
        assert made["status"] == "open"
        _round(client, seconds=901 + 901)  # The lease of the broken attempt is over: the same appointment comes again.
        assert [task["id"] for task in _tasks(client)] == [made["id"]]
        assert _ended(client, made["id"])["status"] == "review"


def test_a_disabled_or_deleted_schedule_starts_nothing_and_missed_time_is_not_made_up_for(workspace):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _schedule(client, owner, agent)
        item = f"{TRIGGERS}/{BRIEFING}"
        assert client.put(item, json={"expected_version": 1, "changes": {"enabled": False}}).status_code == 200
        _round(client, seconds=901)
        assert _tasks(client) == []

        path = workspace / "state" / "mile201.scheduler.db"
        with sqlite3.connect(path) as conn:  # As if the appointment had passed while the schedule was off.
            conn.execute("UPDATE jobs SET next_due_at=?", ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),))
        assert client.put(item, json={"expected_version": 2, "changes": {"enabled": True}}).status_code == 200
        _round(client)
        assert _tasks(client) == [] and _last(client)["reason_code"] == "before_last_change"

        assert client.request("DELETE", item, json={"expected_version": 3}).status_code == 200
        _round(client, days=1)
        assert _tasks(client) == [] and calls == []


def test_a_change_keeps_an_appointment_that_is_already_due(workspace):
    with _host(workspace) as (client, owner, _, _):
        _schedule(client, owner, _agent(client, owner))
        item, path = f"{TRIGGERS}/{BRIEFING}", workspace / "state" / "mile201.scheduler.db"

        def due():  # As if the appointment had come a moment ago, before the next round.
            with sqlite3.connect(path) as conn:
                conn.execute("UPDATE jobs SET next_due_at=? WHERE enabled=1",
                             ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
            time.sleep(0.01)

        with sqlite3.connect(path) as conn:  # The schedule is older than the appointment.
            conn.execute("UPDATE agent_trigger_definitions SET updated_at=?",
                         ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),))
        due()
        changes = {"payload": {"title": "Morgenbriefing", "text": "Neuer Text."}}
        assert client.put(item, json={"expected_version": 1, "changes": changes}).status_code == 200
        (task,) = _tasks(client)
        assert "Fasse den Tag zusammen." in _task_now(client, task["id"])["description"]
        _round(client)
        assert len(_tasks(client)) == 1  # Not a second time with the new text.
        assert client.put(item, json={"expected_version": 2, "changes": {"enabled": False}}).status_code == 200
        assert len(_tasks(client)) == 1


def test_a_change_waits_for_an_appointment_that_is_being_started(workspace, monkeypatch):
    with _host(workspace) as (client, owner, _, _):
        _schedule(client, owner, _agent(client, owner))
        store, claimed, go_on = client.app.state.routines.scheduler.module.SchedulerStore, threading.Event(), threading.Event()
        claim = store.claim_due

        def slow(self, *args, **kwargs):
            jobs = claim(self, *args, **kwargs)
            if jobs and not claimed.is_set():
                claimed.set()
                go_on.wait(10)
            return jobs

        monkeypatch.setattr(store, "claim_due", slow)
        with ThreadPoolExecutor(2) as pool:
            round_ = pool.submit(_round, client, seconds=901)
            assert claimed.wait(10)
            change = pool.submit(client.request, "DELETE", f"{TRIGGERS}/{BRIEFING}", json={"expected_version": 1})
            time.sleep(0.3)
            waited = not change.done()
            go_on.set()
            round_.result(20)
            assert waited and change.result(20).status_code == 200
        with sqlite3.connect(workspace / "state" / "mile201.scheduler.db") as conn:
            assert conn.execute("SELECT count(*) FROM runs WHERE status='claimed'").fetchone()[0] == 0


def test_a_lost_agent_or_device_ends_the_schedule_with_a_reason(workspace):
    with _host(workspace) as (client, owner, calls, _):
        kept, gone = _agent(client, owner), _agent(client, owner, name="gone-role", title="Gone")
        _schedule(client, owner, kept, identifier="kept")
        _schedule(client, owner, gone, identifier="gone")
        assert client.delete(f"{BLUEPRINTS}/{gone}", params={"expected_version": 1}).status_code == 200
        reader = device_headers(client)
        assert client.post("/api/device-auth/logout", headers=owner).status_code == 204
        client.headers.update(reader)
        _round(client, seconds=901)
        assert {_last(client, name)["reason_code"] for name in ("kept", "gone")} == {"agent_missing"}
        pause = {"expected_version": 1, "changes": {"enabled": False}}
        assert client.put(f"{TRIGGERS}/gone", json=pause).status_code == 200
        assert _tasks(client) == [] and calls == []


def test_only_a_complete_order_for_an_own_agent_is_accepted(workspace):
    with _host(workspace) as (client, owner, _, _release):
        agent, peer = _agent(client, owner), device_headers(client)
        name = f"system-blueprint-{agent}"
        good = _draft(agent_id=name, executor="agent", payload={"title": "Morgen", "text": "Los"})
        for changes in (
            {"agent_id": "assistant"}, {"agent_id": "system-blueprint-999"}, {"payload": {}}, {"executor": "noop"},
            {"payload": {"title": "Morgen", "text": " "}}, {"payload": {"title": "x" * 161, "text": "Los"}},
            {"payload": {"title": "Morgen", "text": "Los", "command": "x"}},
            {"payload": {"title": "Morgen", "text": "Los", "include_tasks": "yes"}},
            {"schedule": {"kind": "interval", "seconds": 299}}, {"authorities": [{"source": "other"}]},
            {"schedule": {"kind": "cron", "expression": "* * * * *"}},
            {"schedule": {"kind": "cron", "expression": "0,4,30 7 * * *"}},
        ):
            assert client.post(TRIGGERS, json={**good, **changes}).status_code == 422, changes
        never = {"schedule": {"kind": "cron", "expression": "never"}}
        assert client.post(TRIGGERS, json={**good, **never}).status_code == 400
        assert client.post(TRIGGERS, headers=peer, json=good).status_code == 422
        assert client.get(TRIGGERS).json()["triggers"] == []

        assert client.post(TRIGGERS, json=good).status_code == 201
        item = f"{TRIGGERS}/{good['id']}"
        for changes in ({"payload": {}}, {"executor": "noop"}, {"agent_id": "assistant"}):
            assert client.put(item, json={"expected_version": 1, "changes": changes}).status_code == 422, changes
        # Any device may pause a schedule, as it may delete it. Only the owner of the agent starts it again.
        assert client.put(item, headers=peer, json={"expected_version": 1, "changes": {"enabled": False}}).status_code == 200
        assert client.put(item, headers=peer, json={"expected_version": 2, "changes": {"enabled": True}}).status_code == 422
        every_five = {"enabled": True, "schedule": {"kind": "cron", "expression": "*/5 * * * *"}}
        assert client.put(item, json={"expected_version": 2, "changes": every_five}).status_code == 200


def test_the_host_runs_rounds_by_itself_and_goes_on_after_a_broken_one(workspace, monkeypatch):
    monkeypatch.setattr(routines.Routines, "open", OPEN)
    monkeypatch.setattr(routines, "POLL_SECONDS", 0.05)
    seen = []

    def tick(_self, now=None):
        seen.append(now)
        if len(seen) == 2:
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(routines.Routines, "tick", tick)
    with _host(workspace) as (client, *_):
        for _ in range(200):
            if len(seen) > 3:
                break
            time.sleep(0.05)
        assert len(seen) > 3 and client.get(STATUS).json()["execution_reason_code"] is None
    count = len(seen)
    time.sleep(0.3)
    assert len(seen) == count  # Closing the host ends the rounds.


def test_a_second_host_on_the_workspace_leaves_the_schedules_alone(workspace, monkeypatch):
    monkeypatch.setattr(routines.Routines, "open", OPEN)
    monkeypatch.setattr(routines, "POLL_SECONDS", 0.05)
    with _host(workspace) as (first, *_), _host(workspace) as (second, *_):
        rounds = []
        monkeypatch.setattr(second.app.state.routines, "tick", lambda now=None: rounds.append(now))
        time.sleep(0.5)
        assert first.app.state.routines.runs.holds_workspace and not second.app.state.routines.runs.holds_workspace
        assert rounds == []


@pytest.mark.parametrize("revoke", ["profile", "trigger", "ungranted"])
def test_a_waiting_appointment_reads_no_list_after_revocation(workspace, monkeypatch, revoke):
    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _task(client, owner, "OTHER_TASK_TITLE", "")
        if revoke != "ungranted":
            assert _grants(client, owner, agent, allow_task_context=True).status_code == 200
        payload = {"title": "Morgenbriefing", "text": "Zusammenfassen", "include_tasks": True}
        _schedule(client, owner, agent, payload=payload)
        service = client.app.state.routines
        monkeypatch.setattr(service, "_open_tasks", lambda _conn: pytest.fail("No access to other tasks permitted"))
        with monkeypatch.context() as pause:
            pause.setattr(service, "_start_next", lambda _store: None)
            _round(client, seconds=901)
        task, = _tasks(client)
        assert "OTHER_TASK_TITLE" not in task["description"] and not calls
        if revoke == "profile":
            assert _grants(client, owner, agent, allow_task_context=False).status_code == 200
        elif revoke == "trigger":
            change = {"expected_version": 1, "changes": {"payload": {**payload, "include_tasks": False}}}
            assert client.put(f"{TRIGGERS}/{BRIEFING}", json=change).status_code == 200
        _round(client, seconds=902)
        assert _ended(client, task["id"])["status"] == "review"
        assert "OTHER_TASK_TITLE" not in str(calls) and "Offene Aufgaben" not in str(calls)


def _old_schedule(workspace, version, *, include_tasks=True, enabled=True):
    path = workspace / "state" / "mile201.db"
    path.parent.mkdir(exist_ok=True)
    owner = _legacy_agent(path, version)
    scheduler = SchedulerConfiguration(path, AdapterRegistry())
    schedule = _draft(id=BRIEFING, agent_id="system-blueprint-7", executor="agent", enabled=enabled,
                      payload={"title": "Morgenbriefing", "text": "Test", "include_tasks": include_tasks})
    scheduler._project(scheduler.store(), "create", identifier=BRIEFING, body=schedule)
    return owner, Mile201DB(path)


@pytest.mark.parametrize("version, include, enabled, trusted, granted", [
    (5, True, True, True, False), (6, True, True, True, False), (7, True, True, True, True),
    (8, True, True, True, True), (8, True, False, True, False), (8, False, True, True, False),
    (8, True, True, False, False),
])
def test_only_verified_legacy_schedules_receive_task_context(workspace, version, include, enabled, trusted, granted):
    owner, db = _old_schedule(workspace, version, include_tasks=include, enabled=enabled)
    if not trusted:
        with db._connect() as conn:
            conn.execute("PRAGMA user_version=0")
    db.init()  # A separate CLI initialization can precede the first runtime startup.
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        client.headers.update(owner)
        profile, = client.get(AGENTS).json()["agents"]
        assert profile["allow_task_context"] is granted
        assert profile["memory_mode"] == ("private" if trusted and version >= 7 else "none")
        _task(client, owner, "SYNTHETIC_LIST_ENTRY", "")
        _round(client, seconds=901)
        if enabled:
            task, = _tasks(client)
            assert _ended(client, task["id"])["status"] == "review"
            assert ("SYNTHETIC_LIST_ENTRY" in str(calls)) is granted
        else:
            assert not _tasks(client) and not calls


def test_a_null_after_completion_never_reopens_a_schedule_grant(workspace, monkeypatch):
    owner, db = _old_schedule(workspace, 8)
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            assert client.get(AGENTS, headers=owner).json()["agents"][0]["allow_task_context"] is True
            with db._connect() as conn:
                conn.execute("UPDATE device_agent_profiles SET allow_task_context=NULL, memory_mode='both'")
            service = client.app.state.routines
            with monkeypatch.context() as check:
                check.setattr(service.scheduler, "store", lambda: pytest.fail("A NULL alone cannot authorize a lookup"))
                service._migrate_task_context()
        with local_client(_app(workspace, config)) as client:
            client.headers.update(owner)
            profile, = client.get(AGENTS).json()["agents"]
            assert profile["allow_task_context"] is False and profile["memory_mode"] == "none"
            _task(client, owner, "SYNTHETIC_LIST_ENTRY", "")
            _round(client, seconds=901)
            task, = _tasks(client)
            assert _ended(client, task["id"])["status"] == "review"
            assert calls and "SYNTHETIC_LIST_ENTRY" not in str(calls)


def test_interrupted_task_context_check_retries_as_one_transaction(workspace):
    owner, db = _old_schedule(workspace, 8)
    db.init()
    with db._connect() as conn:
        conn.executescript("""
            CREATE TABLE test_fault (active INTEGER);
            INSERT INTO test_fault VALUES (1);
            CREATE TRIGGER interrupt_completion BEFORE UPDATE ON schema_migrations
            WHEN OLD.version=9 AND (SELECT active FROM test_fault)=1
            BEGIN SELECT RAISE(ABORT, 'interrupted'); END;
        """)
    with model_server() as (config, calls, _):
        with pytest.raises(DatabaseSchemaError, match="interrupted") as error:
            _app(workspace, config)
        assert isinstance(error.value.__cause__, sqlite3.IntegrityError)
        assert not calls
        with db._connect() as conn:
            assert conn.execute("SELECT allow_task_context FROM device_agent_profiles").fetchone()[0] is None
            conn.execute("UPDATE test_fault SET active=0")
        with local_client(_app(workspace, config)) as client:
            assert client.get(AGENTS, headers=owner).json()["agents"][0]["allow_task_context"] is True
            assert _grants(client, owner, 7, allow_task_context=False).status_code == 200
        with local_client(_app(workspace, config)) as client:
            assert client.get(AGENTS, headers=owner).json()["agents"][0]["allow_task_context"] is False


def test_legacy_task_list_grant_is_migrated_once_without_replaying_old_text(workspace, monkeypatch):
    owner, _ = _old_schedule(workspace, 8)
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        client.headers.update(owner)
        service = client.app.state.routines
        agent = 7
        other = _agent(client, owner, name="other", title="Other")
        assert _grants(client, owner, agent, memory_mode="none").json()["allow_task_context"] is True
        assert _grants(client, owner, other, memory_mode="none").json()["allow_task_context"] is False
        assert _grants(client, owner, agent, allow_task_context=False).status_code == 200
        service._migrate_task_context()
        assert _grants(client, owner, agent, memory_mode="none").json()["allow_task_context"] is False
        with monkeypatch.context() as pause:
            pause.setattr(service, "_start_next", lambda _store: None)
            _round(client, seconds=901)
        task, = _tasks(client)
        with service.db._connect() as conn:
            conn.execute("UPDATE device_agent_appointments SET include_tasks=NULL")
            conn.execute("UPDATE tasks SET description=description || ? WHERE id=?",
                         ("\r\n\r\nOffene Aufgaben (1):\r\n- HISTORICAL_TITLE (Priorität hoch, offen, seit 01.01.2026)"
                          "\r\n\r\nNachtrag nach der Liste", task["id"]))
        _round(client, seconds=902)
        assert _ended(client, task["id"])["status"] == "review"
        assert "HISTORICAL_TITLE" not in str(calls) and "Test" in str(calls)
        assert "Nachtrag nach der Liste" in calls[0]["messages"][-1]["content"]
        assert "HISTORICAL_TITLE" in service.db.get_task(task["id"])["description"]  # Original kept on disk.


def test_ambiguous_historical_list_keeps_the_original_and_never_reaches_the_model(workspace, monkeypatch):
    with _host(workspace) as (client, owner, calls, _):
        service = client.app.state.routines
        _schedule(client, owner, _agent(client, owner))
        with monkeypatch.context() as pause:
            pause.setattr(service, "_start_next", lambda _store: None)
            _round(client, seconds=901)
        task, = _tasks(client)
        original = "Text\r\n\r\nOffene Aufgaben (2):\r\n- HISTORICAL_TITLE\r\n\r\nNachtrag"
        with service.db._connect() as conn:
            conn.execute("UPDATE device_agent_appointments SET include_tasks=NULL")
            conn.execute("UPDATE tasks SET description=? WHERE id=?", (original, task["id"]))
        _round(client, seconds=902)
        blocked = _ended(client, task["id"])
        assert calls == [] and blocked["status"] == "blocked" and blocked["description"] == original
        assert blocked["metadata"]["agent_run"]["error_code"] == "agent_run_legacy_task_list_ambiguous"

def test_old_schedule_retry_is_not_advertised_or_run_on_a_new_role(workspace):
    from test_agent_retries import _later, _runs, _wait_for

    from mile201.agent_runs import RETRY_DELAYS

    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _schedule(client, owner, agent, text="DEAD")
        _round(client, seconds=901)
        _wait_for(lambda: len(calls) == 1 and not client.get(AGENTS).json()["agents"][0]["running"])
        old, = _runs(client)
        assert old["next_attempt_at"]
        _edit_role(client)
        url = f"{TRIGGERS}/{BRIEFING}"
        assert client.put(url, json={"expected_version": 1, "changes": {"enabled": False}}).status_code == 200
        assert _setup(client, owner, agent, expected=2, auto_work=True).status_code == 200
        assert client.put(url, json={"expected_version": 2, "changes": {"enabled": True}}).status_code == 200
        _later(client, RETRY_DELAYS[-1])
        _round(client, seconds=902)
        current, = _runs(client)
        assert current["next_attempt_at"] is None and len(calls) == 1
        assert current["task_id"] == old["task_id"] and current["task_status"] == "open"

def test_a_schedule_whose_role_disappeared_produces_no_new_task(workspace):
    from test_roles import MODULE

    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        _schedule(client, owner, agent)
        (workspace / "modules" / MODULE).rename(workspace / "removed")
        _round(client, seconds=901)
        assert _tasks(client) == [] and not calls
        assert _last(client)["reason_code"] == "agent_role_source_removed"

@pytest.mark.parametrize("control", ["pause", "revise", "disable", "role", "lease"])
def test_worker_admission_rechecks_the_current_authority_after_queueing(workspace, control, monkeypatch):
    from mile201 import task_leases

    with _host(workspace) as (client, owner, calls, _):
        agent = _agent(client, owner)
        runs = client.app.state.routines.runs
        gate = runs.chat.turns
        if control in ("pause", "revise"):
            _schedule(client, owner, agent)
        else:
            assert _setup(client, owner, agent, auto_work=True).status_code == 200
            _task(client, owner, "Morgenbriefing", f"system-blueprint-{agent}")
        with gate.worker(runs.chat.active, "holding-model", timeout=1) as granted:
            assert granted
            if control in ("pause", "revise"):
                _round(client, seconds=901)
            else:
                runs.work_once(threading.Event())
            task, = _tasks(client)
            for _ in range(80):
                run = client.get(AGENTS).json()["agents"][0]["last_run"]
                if run and run.get("model_phase") == "waiting":
                    break
                time.sleep(0.025)
            else:
                raise AssertionError("worker did not wait")
            assert not calls and task["status"] == "in_progress"
            if control in ("pause", "revise"):
                url = f"{TRIGGERS}/{BRIEFING}"
                changes = {"enabled": False} if control == "pause" else {"payload": {"title": "Changed", "text": "Updated"}}
                assert client.put(url, json={"expected_version": 1, "changes": changes}).status_code == 200
            elif control == "disable":
                assert _setup(client, owner, agent, auto_work=False).status_code == 200
            elif control == "role":
                (workspace / "modules").rename(workspace / "withdrawn")
            else:
                # The public API already rejects claims while a worker holds the task.
                # Exercise the last-line check independently of that upstream safeguard.
                monkeypatch.setattr(task_leases, "reserved", lambda _conn, key: key == task["id"])
        for _ in range(100):
            summary = client.get("/api/agent-studio/runs").json()["runs"][0]
            if summary["state"] != "running":
                break
            time.sleep(0.025)
        assert not calls
        assert summary["state"] == "blocked" and summary["run"] == run["generation"]
        assert summary["next_attempt_at"] is None
        assert summary["reason_code"] == {
            "pause": "agent_schedule_inactive", "revise": "agent_schedule_inactive",
            "disable": "agent_run_auto_disabled", "role": "agent_role_source_removed",
            "lease": "agent_run_task_changed",
        }[control]
