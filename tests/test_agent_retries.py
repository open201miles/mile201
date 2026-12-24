"""A temporary failure is tried again a few times, by itself and with growing pauses. Everything else is not."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_agent_profiles import AGENTS, _setup
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS
from test_scheduler import LIBRARY
from test_task_worker import _agent, _read, _round, _run, _task, _wait_for, worker_host  # noqa: F401

from mile201 import agent_runs
from mile201.agent_runs import RETRY_DELAYS

RETURNS = "/api/agent-studio/runs"


@pytest.fixture
def host(worker_host, monkeypatch):  # noqa: F811
    """The worker's host with a model whose next answers a test can choose."""
    app, calls, release = worker_host
    outcomes = []

    async def ask(_module, _provider, persona, prompt, _generation):
        calls.append((persona, prompt))
        status = outcomes.pop(0) if outcomes else "ok"
        return SimpleNamespace(ok=status == "ok", status=status, answer=f"Result for {prompt}")

    monkeypatch.setattr(agent_runs, "ask_model", ask)
    return app, calls, outcomes, release


def _later(client, seconds):
    """Let time pass for every finished run."""
    with client.app.state.db._connect() as conn:
        for row in conn.execute("SELECT rowid, finished_at FROM device_agent_runs WHERE finished_at IS NOT NULL").fetchall():
            moved = datetime.fromisoformat(row["finished_at"]) - timedelta(seconds=seconds)
            conn.execute("UPDATE device_agent_runs SET finished_at=? WHERE rowid=?", (moved.isoformat(), row["rowid"]))


def _attempt(client, task, *, count):
    """One round of the worker, up to the end of the run it starts."""
    _round(client)
    _wait_for(lambda: not client.get(AGENTS).json()["agents"][0]["running"])
    with client.app.state.db._connect() as conn:
        assert conn.execute("SELECT count(*) FROM device_agent_runs WHERE task_id=?", (task,)).fetchone()[0] == count
    return _read(client, task)


def _returns(client, **query):
    response = client.get(RETURNS, params=query)
    assert response.status_code == 200, response.text
    return response.json()["returns"]


def test_a_temporary_failure_is_tried_again_after_a_pause_and_keeps_the_task_text(host):
    app, calls, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        _agent(client, auto_work=True)
        task = _task(client, "Work", description="Original text.")
        outcomes += ["backend_error", "backend_error"]
        waiting = _attempt(client, task, count=1)
        assert waiting["status"] == "open" and waiting["description"] == "Original text."
        note = waiting["metadata"]["agent_run"]
        assert (note["state"], note["error_code"], note["attempt"]) == ("blocked", "agent_run_model_failed", 1)
        pause = datetime.fromisoformat(note["next_attempt_at"]) - datetime.now(timezone.utc)
        assert timedelta(seconds=RETRY_DELAYS[0] - 10) < pause <= timedelta(seconds=RETRY_DELAYS[0])

        _attempt(client, task, count=1)  # Too early.
        _later(client, RETRY_DELAYS[0])
        assert _attempt(client, task, count=2)["metadata"]["agent_run"]["attempt"] == 2
        _later(client, RETRY_DELAYS[0])
        _attempt(client, task, count=2)  # The second pause is longer.
        _later(client, RETRY_DELAYS[1])
        done = _attempt(client, task, count=3)
        assert done["status"] == "review" and done["description"].endswith("Result for Work\n\nOriginal text.")
        assert "Blockiert" not in done["description"] and "next_attempt_at" not in done["metadata"]["agent_run"]
        assert [prompt for _, prompt in calls] == ["Work\n\nOriginal text."] * 3
        assert [(row["attempt"], row["next_attempt_at"], row["task_status"]) for row in _returns(client)] == [
            (2, None, "review"), (1, None, "review")]


def test_the_last_failure_blocks_the_task_and_every_reason_stays_readable(host):
    app, calls, outcomes, _ = host
    attempts = len(RETRY_DELAYS) + 1
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        task = _task(client, "Work")
        outcomes += ["backend_error"] * 20
        for count in range(1, attempts + 1):
            ended = _attempt(client, task, count=count)
            assert ended["status"] == ("blocked" if count == attempts else "open")
            _later(client, RETRY_DELAYS[-1])
        assert ended["description"].count("Blockiert:") == 1 and f"{attempts} Versuche" in ended["description"]
        assert "next_attempt_at" not in ended["metadata"]["agent_run"]
        # A person can open the task again. That gives no new attempts by itself.
        assert client.patch(f"/api/tasks/{task}", json={"status": "open", "expected_version": ended["version"]}).status_code == 200
        _attempt(client, task, count=attempts)
        assert len(calls) == attempts

        rows = _returns(client)
        assert [row["attempt"] for row in rows] == list(range(attempts, 0, -1))
        assert all(row["next_attempt_at"] is None for row in rows)
        assert rows[0] == {
            "generation": rows[0]["generation"], "worker_id": f"system-blueprint-{agent}", "agent": "Review documentation",
            "task_id": task, "task_title": "Work", "task_status": "open", "state": "blocked",
            "error_code": "agent_run_model_failed", "reason": f"Das lokale Modell hat nicht geantwortet. {attempts} Versuche.",
            "started_at": rows[0]["started_at"], "finished_at": rows[0]["finished_at"], "attempt": attempts, "next_attempt_at": None,
        }
        assert client.get(f"{BLUEPRINTS}/{agent}/runs/{rows[-1]['generation']}").json()["result"] == rows[-1]["reason"]
        assert [row["attempt"] for row in _returns(client, limit=2)] == [attempts, attempts - 1]


@pytest.mark.parametrize("outcome", ["input_limit", "tool_limit"])
def test_a_lasting_reason_blocks_at_once(host, outcome):
    app, calls, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        _agent(client, auto_work=True)
        task = _task(client, "Work")
        outcomes += [outcome]
        assert _attempt(client, task, count=1)["status"] == "blocked"
        _later(client, 10 * RETRY_DELAYS[-1])
        _attempt(client, task, count=1)
        returned, = _returns(client)
        assert returned["next_attempt_at"] is None and returned["reason"] and len(calls) == 1


def test_a_waiting_task_does_not_hold_up_others_and_a_person_can_start_it_early(host):
    app, calls, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        first = _task(client, "First", priority="critical")
        second = _task(client, "Second", priority="low")
        outcomes += ["backend_error"]
        _attempt(client, first, count=1)
        assert _attempt(client, second, count=1)["status"] == "review"
        listed = client.get(AGENTS).json()
        started = client.post(f"{BLUEPRINTS}/{agent}/start", json={
            "expected_version": 1, "configuration_version": listed["configuration_version"], "start_request_id": "e" * 32})
        assert started.status_code == 200
        _run(client, agent, first, state="completed")
        assert [prompt for _, prompt in calls] == ["First", "Second", "First"]


def test_without_automatic_work_nothing_starts_by_itself(host):
    app, calls, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client)
        task = _task(client, "Work")
        outcomes += ["backend_error"]
        client.post(f"{BLUEPRINTS}/{agent}/start", json={
            "expected_version": 1, "configuration_version": client.get(AGENTS).json()["configuration_version"],
            "start_request_id": "f" * 32})
        _run(client, agent, task, state="blocked")
        assert _read(client, task)["status"] == "blocked"
        assert _returns(client)[0]["next_attempt_at"] is None

        # Turning automatic work off also ends pending attempts. A task that was left open stays open.
        assert _setup(client, None, agent, auto_work=True).status_code == 200
        pending = _task(client, "Pending")
        outcomes += ["backend_error"]
        assert _attempt(client, pending, count=1)["status"] == "open"
        assert _returns(client)[0]["next_attempt_at"]
        assert _setup(client, None, agent, auto_work=False).status_code == 200
        _later(client, RETRY_DELAYS[0])
        assert _attempt(client, pending, count=1)["status"] == "open"
        assert _returns(client)[0]["next_attempt_at"] is None and len(calls) == 2


def test_a_stopped_run_is_never_repeated(worker_host):  # noqa: F811
    app, calls, release = worker_host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        task = _task(client, "Wait")
        _round(client)
        _wait_for(lambda: calls)
        generation = _run(client, agent, task, state="running")["execution"]["generation"]
        assert client.post(f"{BLUEPRINTS}/{agent}/runs/{generation}/stop").status_code == 200
        release.set()
        _later(client, 10 * RETRY_DELAYS[-1])
        assert _attempt(client, task, count=1)["status"] == "open" and len(calls) == 1
        returned, = _returns(client)
        assert (returned["error_code"], returned["next_attempt_at"]) == ("agent_run_stopped", None)


def test_a_host_restart_repeats_the_interrupted_run_once_its_pause_is_over(worker_host):  # noqa: F811
    app, calls, release = worker_host
    with local_client(app()) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        _agent(client, auto_work=True)
        task = _task(client, "Wait")
        _round(client)
        _wait_for(lambda: calls)
    with local_client(app()) as restarted:
        restarted.headers.update(owner)
        returned, = _returns(restarted)
        assert (returned["state"], returned["error_code"]) == ("interrupted", "agent_run_interrupted")
        assert returned["next_attempt_at"] == _read(restarted, task)["metadata"]["agent_run"]["next_attempt_at"]
        _attempt(restarted, task, count=1)
        release.set()
        _later(restarted, RETRY_DELAYS[0])
        assert _attempt(restarted, task, count=2)["status"] == "review" and len(calls) == 2


def test_returns_belong_to_the_device_that_set_up_the_agent(host):
    app, _, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        task = _task(client, "Work")
        outcomes += ["tool_limit"]
        _attempt(client, task, count=1)
        assert client.get(RETURNS, headers=device_headers(client)).json()["returns"] == []
        assert client.get(RETURNS, headers={"Authorization": "Bearer wrong"}).status_code == 401
        for limit in (0, 51, "x"):
            assert client.get(RETURNS, params={"limit": limit}).status_code == 422
        assert any(row["path"] == RETURNS for row in client.get("/api/gui/capabilities").json()["endpoints"])
        # A deleted role or task leaves the receipt readable.
        assert client.delete(f"{BLUEPRINTS}/{agent}?expected_version=1").status_code == 200
        with client.app.state.db._connect() as conn:
            conn.execute("DELETE FROM tasks WHERE id=?", (task,))
        returned, = _returns(client)
        assert (returned["agent"], returned["task_title"], returned["task_status"]) == ("Review documentation", None, None)


def test_a_schedule_repeats_its_own_task_and_skips_appointments_meanwhile(tmp_path, monkeypatch):
    pytest.importorskip("miles201_chat")
    pytest.importorskip(LIBRARY)
    import test_routines as schedules
    from test_roles import _module

    monkeypatch.setattr(schedules.routines, "POLL_SECONDS", 3600)
    _module(tmp_path)
    with schedules._host(tmp_path) as (client, owner, calls, _):
        agent = schedules._agent(client, owner)
        schedules._schedule(client, owner, agent, text="DEAD")

        def ended(count):
            _wait_for(lambda: len(calls) >= count and not client.get(AGENTS).json()["agents"][0]["running"])
            return schedules._tasks(client)

        schedules._round(client, seconds=901)
        task, = ended(1)
        assert task["status"] == "open" and task["metadata"]["agent_run"]["next_attempt_at"]
        schedules._round(client, seconds=1801)  # The next appointment waits for the attempts of this one.
        assert len(ended(1)) == 1 and schedules._last(client)["reason_code"] == "previous_task_unfinished"
        for count in range(2, len(RETRY_DELAYS) + 2):
            _later(client, RETRY_DELAYS[-1])
            schedules._round(client, seconds=1801)
            task, = ended(count)
        assert task["status"] == "blocked"
        schedules._round(client, seconds=2701)
        assert len(ended(len(RETRY_DELAYS) + 2)) == 2


def test_an_older_appointment_is_not_repeated_after_a_newer_one(tmp_path, monkeypatch):
    pytest.importorskip("miles201_chat")
    pytest.importorskip(LIBRARY)
    import test_routines as schedules
    from test_roles import _module

    monkeypatch.setattr(schedules.routines, "POLL_SECONDS", 3600)
    _module(tmp_path)
    with schedules._host(tmp_path) as (client, owner, calls, _):
        schedules._schedule(client, owner, schedules._agent(client, owner))
        for count, seconds in enumerate((901, 1801), start=1):
            schedules._round(client, seconds=seconds)
            _wait_for(lambda: len(schedules._tasks(client)) == count
                      and schedules._tasks(client)[-1]["status"] == "review")
        # What an earlier version left behind: an interrupted run whose task is still open.
        old = schedules._tasks(client)[0]["id"]
        with client.app.state.db._connect() as conn:
            conn.execute("UPDATE tasks SET status='open' WHERE id=?", (old,))
            conn.execute("UPDATE device_agent_runs SET state='interrupted', error_code='agent_run_interrupted' WHERE task_id=?", (old,))
        _later(client, RETRY_DELAYS[-1])
        assert _returns(client)[0]["next_attempt_at"] is None
        schedules._round(client, seconds=2701)
        _wait_for(lambda: len(schedules._tasks(client)) == 3 and schedules._tasks(client)[-1]["status"] == "review")
        assert _read(client, old)["status"] == "open" and len(calls) == 3
