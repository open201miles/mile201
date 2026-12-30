"""A temporary failure is tried again a few times, by itself and with growing pauses. Everything else is not."""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_agent_profiles import AGENTS, _setup
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS
from test_scheduler import LIBRARY
from test_task_worker import _agent, _read, _round, _run, _task, _wait_for, worker_host  # noqa: F401

from mile201 import agent_runs, routines
from mile201.agent_runs import RETRY_DELAYS

RUNS = "/api/agent-studio/runs"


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


def _runs(client, **query):
    response = client.get(RUNS, params=query)
    assert response.status_code == 200, response.text
    return response.json()["runs"]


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
        assert [(row["attempt"], row["next_attempt_at"], row["task_status"]) for row in _runs(client)] == [
            (3, None, "review"), (2, None, "review"), (1, None, "review")]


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

        rows = _runs(client)
        assert [row["attempt"] for row in rows] == list(range(attempts, 0, -1))
        assert all(row["next_attempt_at"] is None for row in rows)
        assert rows[0] == {
            "run": rows[0]["run"], "agent_id": f"system-blueprint-{agent}", "agent_name": "Review documentation", "own": True,
            "task_id": task, "task_title": "Work", "task_status": "open", "state": "blocked",
            "reason_code": "agent_run_model_failed", "started_at": rows[0]["started_at"], "ended_at": rows[0]["ended_at"],
            "attempt": attempts, "next_attempt_at": None, "start_cause": {"kind": "automatic"},
        }
        receipt = client.get(f"{BLUEPRINTS}/{agent}/runs/{rows[0]['run']}").json()
        assert receipt["result"] == f"Das lokale Modell hat nicht geantwortet. {attempts} Versuche."
        assert [row["attempt"] for row in _runs(client, limit=2)] == [attempts, attempts - 1]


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
        returned, = _runs(client)
        assert returned["next_attempt_at"] is None and returned["reason_code"] and len(calls) == 1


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
        assert _runs(client)[0]["next_attempt_at"] is None

        # Turning automatic work off also ends pending attempts. A task that was left open stays open.
        assert _setup(client, None, agent, auto_work=True).status_code == 200
        pending = _task(client, "Pending")
        outcomes += ["backend_error"]
        assert _attempt(client, pending, count=1)["status"] == "open"
        assert _runs(client)[0]["next_attempt_at"]
        assert _setup(client, None, agent, auto_work=False).status_code == 200
        _later(client, RETRY_DELAYS[0])
        assert _attempt(client, pending, count=1)["status"] == "open"
        assert _runs(client)[0]["next_attempt_at"] is None and len(calls) == 2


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
        returned, = _runs(client)
        assert (returned["reason_code"], returned["next_attempt_at"]) == ("agent_run_stopped", None)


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
        returned, = _runs(restarted)
        assert (returned["state"], returned["reason_code"]) == ("interrupted", "agent_run_interrupted")
        assert returned["next_attempt_at"] == _read(restarted, task)["metadata"]["agent_run"]["next_attempt_at"]
        _attempt(restarted, task, count=1)
        release.set()
        _later(restarted, RETRY_DELAYS[0])
        assert _attempt(restarted, task, count=2)["status"] == "review" and len(calls) == 2


def _start(client, agent, request_id):
    return client.post(f"{BLUEPRINTS}/{agent}/start", json={
        "expected_version": 1, "configuration_version": client.get(AGENTS).json()["configuration_version"],
        "start_request_id": request_id})


def _age(client, task, **by):
    """Let the last run of a task have happened earlier."""
    with client.app.state.db._connect() as conn:
        row = conn.execute("SELECT max(rowid) AS id, started_at, finished_at FROM device_agent_runs WHERE task_id=?", (task,)).fetchone()
        moved = [value and (datetime.fromisoformat(value) - timedelta(**by)).isoformat() for value in row[1:]]
        conn.execute("UPDATE device_agent_runs SET started_at=?, finished_at=? WHERE rowid=?", (*moved, row["id"]))
        conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (moved[1] or moved[0], task))


def test_a_stop_during_the_pause_ends_the_attempts_also_after_a_restart(host):
    app, calls, outcomes, _ = host
    with local_client(app()) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, auto_work=True)
        task = _task(client, "Work", description="Original text.")
        outcomes += ["backend_error"] * 2
        _attempt(client, task, count=1)
        _later(client, RETRY_DELAYS[0])
        _attempt(client, task, count=2)
        latest, first = _runs(client)
        # An older run has no say in what follows the latest one.
        assert client.post(f"{BLUEPRINTS}/{agent}/runs/{first['run']}/stop").status_code == 200
        assert _runs(client) == [latest, first] and latest["next_attempt_at"]
        for _ in range(3):
            stopped = client.post(f"{BLUEPRINTS}/{agent}/runs/{latest['run']}/stop")
            assert stopped.status_code == 200
            execution = stopped.json()["execution"]
            assert (execution["state"], execution["error_code"]) == ("interrupted", "agent_run_stopped")
            assert stopped.json()["result"] == "Das lokale Modell hat nicht geantwortet. Weitere Versuche wurden angehalten."
        shown = _read(client, task)
        assert (shown["status"], shown["description"]) == ("open", "Original text.")
        assert shown["metadata"]["agent_run"] == {"run": latest["run"], "state": "interrupted", "error_code": "agent_run_stopped"}
    with local_client(app()) as restarted:
        restarted.headers.update(owner)
        for _ in range(3):
            _later(restarted, RETRY_DELAYS[-1])
            assert _attempt(restarted, task, count=2)["status"] == "open"
        assert _runs(restarted)[0]["next_attempt_at"] is None and len(calls) == 2
        assert _start(restarted, agent, "c" * 32).status_code == 200  # A person can still start it.
        _run(restarted, agent, task, state="completed")


@pytest.mark.parametrize("round_", range(5))
def test_a_stop_while_the_failure_is_stored_ends_the_attempts(host, monkeypatch, round_):
    app, calls, outcomes, _ = host
    storing, go_on = threading.Event(), threading.Event()
    settle = agent_runs.AgentRuns._settle

    def slow(self, *result):  # The stop arrives while this holds the lock and waits for it.
        storing.set()
        assert go_on.wait(5)
        settle(self, *result)

    monkeypatch.setattr(agent_runs.AgentRuns, "_settle", slow)
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        task = _task(client, "Work")
        outcomes += ["backend_error"]
        _round(client)
        assert storing.wait(5)
        run = _runs(client)[0]["run"]
        answers = []
        presses = [threading.Thread(target=lambda: answers.append(client.post(f"{BLUEPRINTS}/{agent}/runs/{run}/stop")))
                   for _ in range(3)]
        for press in presses:
            press.start()
        presses[0].join(0.02 * round_)
        go_on.set()
        for press in presses:
            press.join(5)
        assert [answer.json()["execution"]["error_code"] for answer in answers] == ["agent_run_stopped"] * 3
        _later(client, RETRY_DELAYS[-1])
        assert _attempt(client, task, count=1)["status"] == "open"
        assert _runs(client)[0]["next_attempt_at"] is None and len(calls) == 1


def test_a_stopped_run_stays_stopped_after_a_restart(worker_host):  # noqa: F811
    app, calls, release = worker_host
    with local_client(app()) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, auto_work=True)
        task = _task(client, "Wait")
        _round(client)
        _wait_for(lambda: calls)
        run = _runs(client)[0]["run"]
        assert client.post(f"{BLUEPRINTS}/{agent}/runs/{run}/stop").status_code == 200
    release.set()
    with local_client(app()) as restarted:
        restarted.headers.update(owner)
        _later(restarted, RETRY_DELAYS[-1])
        assert _attempt(restarted, task, count=1)["status"] == "open"
        row, = _runs(restarted)
        assert (row["state"], row["reason_code"], row["next_attempt_at"]) == ("interrupted", "agent_run_stopped", None)
        assert len(calls) == 1


def test_only_the_agents_of_paired_devices_go_on(host):
    app, calls, outcomes, _ = host
    with local_client(app()) as client:
        owner, peer = device_headers(client), device_headers(client)
        client.headers.update(owner)
        _agent(client, auto_work=True)
        failed = _task(client, "Work")
        outcomes += ["backend_error"]
        _attempt(client, failed, count=1)
        fresh = _task(client, "Fresh")
        body = client.get(RUNS, headers=peer).json()
        assert body["runs"][0]["next_attempt_at"] and len(body["agents"]) == 1
        client.app.state.db.revoke_device(client.get("/api/device-auth/me").json()["id"])
        client.headers.update(peer)
        _later(client, RETRY_DELAYS[-1])
        for _ in range(2):
            _round(client)
        body = client.get(RUNS).json()
        assert body["agents"] == [] and len(body["runs"]) == 1 and body["runs"][0]["next_attempt_at"] is None
        assert [_read(client, task)["status"] for task in (failed, fresh)] == ["open"] * 2 and len(calls) == 1


@pytest.mark.parametrize("hours, repeated", [(23, True), (25, False)])
def test_a_run_from_before_yesterday_is_handed_back_to_a_person(host, hours, repeated):
    app, calls, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        task = _task(client, "Work", description="Original text.")
        outcomes += ["backend_error"]
        failed = _attempt(client, task, count=1)["metadata"]["agent_run"]["reason"]
        _age(client, task, hours=hours)
        if repeated:
            assert _attempt(client, task, count=2)["status"] == "review" and len(calls) == 2
            return
        assert _runs(client)[0]["next_attempt_at"] is None  # Even before the next round.
        old = _attempt(client, task, count=1)
        assert old["status"] == "blocked" and old["description"].startswith("Original text.\n\n--- Review documentation · ")
        assert old["description"].count("Blockiert:") == 1 and "Öffne die Aufgabe wieder" in old["description"]
        note, row = old["metadata"]["agent_run"], _runs(client)[0]
        assert (note["error_code"], row["reason_code"], row["state"]) == ("agent_run_retry_expired",) * 2 + ("blocked",)
        assert old["description"].endswith(note["reason"]) and "next_attempt_at" not in note
        assert note["reason"].startswith(failed) and len(note["reason"]) > len(failed) > 0  # Why it failed stays readable.
        # A person opens it again. It is neither blocked again nor started without them.
        assert client.patch(f"/api/tasks/{task}", json={"status": "open", "expected_version": old["version"]}).status_code == 200
        assert _attempt(client, task, count=1)["status"] == "open" and len(calls) == 1
        assert _start(client, agent, "d" * 32).status_code == 200
        _run(client, agent, task, state="completed")


def test_a_task_that_a_person_opened_again_is_not_blocked_once_more(host):
    app, calls, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        _agent(client, auto_work=True)
        task = _task(client, "Work", description="Original text.")
        outcomes += ["backend_error"]
        version = _attempt(client, task, count=1)["version"]
        _age(client, task, hours=25)
        for status in ("cancelled", "open"):
            changed = client.patch(f"/api/tasks/{task}", json={"status": status, "expected_version": version})
            assert changed.status_code == 200
            version += 1
        left = _attempt(client, task, count=1)
        assert (left["status"], left["description"], left["version"]) == ("open", "Original text.", version)
        assert _runs(client)[0]["next_attempt_at"] is None and len(calls) == 1


@pytest.mark.parametrize("hours, status", [(1, "open"), (25, "blocked")])
def test_the_first_start_after_a_long_break_does_not_start_old_work(worker_host, hours, status):  # noqa: F811
    """What an earlier version left behind: a run that never ended, because its host died."""
    app, calls, release = worker_host
    with local_client(app()) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, auto_work=True)
        task = _task(client, "Wait")
        kept = _task(client, "Kept", assignee="")
        _round(client)
        _wait_for(lambda: calls)
    with client.app.state.db._connect() as conn:
        conn.execute("UPDATE device_agent_runs SET state='running', error_code=NULL, result=NULL, finished_at=NULL")
        conn.execute("UPDATE tasks SET status='in_progress', metadata_json='{}' WHERE id=?", (task,))
        conn.execute("""INSERT INTO device_agent_runs
                        (generation, service_instance, blueprint_id, start_request_id, task_id, state, error_code,
                         result, started_at, finished_at) VALUES (?,?,?,?,?,?,?,?,?,?)""", (
            "e" * 32, "x", agent, "old-request", kept, "interrupted", "agent_run_interrupted", "x", "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00"))
    _age(client, task, hours=hours)
    release.set()
    with local_client(app()) as restarted:
        restarted.headers.update(owner)
        assert _attempt(restarted, task, count=1)["status"] == status
        _later(restarted, RETRY_DELAYS[0])
        again = _attempt(restarted, task, count=2 if status == "open" else 1)
        assert again["status"] == ("review" if status == "open" else "blocked")
        # Nobody would start this one by itself, so it is left alone.
        assert _read(restarted, kept)["status"] == "open"


def test_a_host_that_dies_in_the_last_attempt_blocks_the_task(worker_host):  # noqa: F811
    app, calls, release = worker_host
    attempts = len(RETRY_DELAYS) + 1
    owner = task = None
    for count in range(1, attempts + 1):
        with local_client(app()) as client:
            owner = owner or device_headers(client)
            client.headers.update(owner)
            if task is None:
                _agent(client, auto_work=True)
                task = _task(client, "Wait")
            assert _read(client, task)["status"] == "open"
            _later(client, RETRY_DELAYS[-1])
            _round(client)
            _wait_for(lambda count=count: len(calls) == count)
    with local_client(app()) as client:
        client.headers.update(owner)
        ended = _read(client, task)
        assert ended["status"] == "blocked" and ended["description"].count("Blockiert:") == 1
        assert ended["description"].endswith(f"Der Host wurde während des Laufs beendet. {attempts} Versuche.")
        row = _runs(client)[0]
        assert (row["state"], row["reason_code"], row["next_attempt_at"]) == ("interrupted", "agent_run_interrupted", None)
        _later(client, RETRY_DELAYS[-1])
        assert _attempt(client, task, count=attempts)["status"] == "blocked" and len(calls) == attempts


def test_a_damaged_schedule_keeps_no_run_from_ending_and_no_host_from_starting(tmp_path, monkeypatch):
    pytest.importorskip("miles201_chat")
    pytest.importorskip(LIBRARY)
    import test_routines as schedules
    from test_agent_runs import _app, _model_busy, model_server
    from test_roles import _module

    monkeypatch.setattr(routines.Routines, "open", lambda _self: None)
    _module(tmp_path)
    with model_server() as (config, calls, release):
        with local_client(_app(tmp_path, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = schedules._agent(client, owner)
            schedules._schedule(client, owner, agent, text="HANG DEAD")
            schedules._round(client, seconds=901)
            _model_busy(calls, 1)
            damaged = sqlite3.connect(client.app.state.routines.scheduler.path)
            damaged.execute("UPDATE agent_trigger_definitions SET config_json='{'")
            damaged.commit()
            damaged.close()
            release.set()
            _wait_for(lambda: _runs(client)[0]["state"] == "blocked")
            task, = schedules._tasks(client)
            assert task["status"] == "blocked" and _runs(client)[0]["next_attempt_at"] is None
            _task(client, "HANG", assignee=f"system-blueprint-{agent}")
            assert _start(client, agent, "b" * 32).status_code == 200  # The run slot is free again.
            _run(client, agent, _runs(client)[0]["task_id"], state="completed")
            # The next host finds a run of this schedule that never ended.
            with client.app.state.db._connect() as conn:
                conn.execute("UPDATE device_agent_runs SET state='running', service_instance='dead' WHERE task_id=?", (task["id"],))
                conn.execute("UPDATE tasks SET status='in_progress' WHERE id=?", (task["id"],))
        with local_client(_app(tmp_path, config)) as restarted:
            restarted.headers.update(owner)
            row = _runs(restarted, task_id=task["id"])[0]
            assert (row["state"], row["reason_code"], row["next_attempt_at"]) == ("interrupted", "agent_run_interrupted", None)
            assert _read(restarted, task["id"])["status"] == "open"


def test_any_fault_while_planning_still_ends_the_run(host, monkeypatch):
    app, _, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        _agent(client, auto_work=True)
        task = _task(client, "Work")
        outcomes += ["backend_error"]
        plan = agent_runs.AgentRuns.planned

        def broken(self, conn, agents=None, *, ending=None):
            if ending:
                raise RuntimeError("synthetic fault")
            return plan(self, conn, agents)

        monkeypatch.setattr(agent_runs.AgentRuns, "planned", broken)
        assert _attempt(client, task, count=1)["status"] == "blocked"


def test_a_stopped_schedule_run_is_not_taken_up_again(tmp_path, monkeypatch):
    pytest.importorskip("miles201_chat")
    pytest.importorskip(LIBRARY)
    import test_routines as schedules
    from test_agent_runs import _app, model_server
    from test_roles import _module

    monkeypatch.setattr(routines.Routines, "open", lambda _self: None)
    _module(tmp_path)
    with model_server() as (config, calls, _):
        with local_client(_app(tmp_path, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = schedules._agent(client, owner)
            schedules._schedule(client, owner, agent, text="DEAD")
            schedules._round(client, seconds=901)
            _wait_for(lambda: _runs(client)[0]["next_attempt_at"])
            row, = _runs(client)
            assert client.post(f"{BLUEPRINTS}/{agent}/runs/{row['run']}/stop").status_code == 200
        with local_client(_app(tmp_path, config)) as restarted:
            restarted.headers.update(owner)
            _later(restarted, RETRY_DELAYS[-1])
            for _ in range(3):
                schedules._round(restarted, seconds=902)
            # The schedule may have looked just before the stop.
            runs = restarted.app.state.routines.runs
            with runs.store.transaction() as conn:
                device = conn.execute("SELECT device_id FROM device_blueprints").fetchone()[0]
            with pytest.raises(agent_runs.HTTPException, match="agent_run_no_task_assigned"):
                runs.start_task(device, agent, "stale-look", row["task_id"])
            stopped, = _runs(restarted)
            assert (stopped["reason_code"], stopped["next_attempt_at"]) == ("agent_run_stopped", None) and len(calls) == 1
            schedules._round(restarted, seconds=1801)  # The next appointment does its work.
            _wait_for(lambda: len(calls) == 2)
            assert len(_runs(restarted)) == 2


def test_an_old_scheduled_run_is_handed_back_before_the_next_appointment_replaces_it(tmp_path, monkeypatch):
    pytest.importorskip("miles201_chat")
    pytest.importorskip(LIBRARY)
    import test_routines as schedules
    from test_roles import _module

    monkeypatch.setattr(routines.Routines, "open", lambda _self: None)
    _module(tmp_path)
    with schedules._host(tmp_path) as (client, owner, calls, _):
        schedules._schedule(client, owner, schedules._agent(client, owner), text="DEAD")
        schedules._round(client, seconds=901)
        _wait_for(lambda: _runs(client)[0]["next_attempt_at"])
        old = _runs(client)[0]["task_id"]
        _age(client, old, hours=25)
        schedules._round(client, seconds=1801)
        _wait_for(lambda: len(calls) == 2)
        assert _read(client, old)["status"] == "blocked" and len(schedules._tasks(client)) == 2
        row, = _runs(client, task_id=old)
        assert row["reason_code"] == "agent_run_retry_expired"


def test_a_schedule_repeats_its_own_task_and_skips_appointments_meanwhile(tmp_path, monkeypatch):
    pytest.importorskip("miles201_chat")
    pytest.importorskip(LIBRARY)
    import test_routines as schedules
    from test_roles import _module

    monkeypatch.setattr(routines.Routines, "open", lambda _self: None)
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

    monkeypatch.setattr(routines.Routines, "open", lambda _self: None)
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
        assert [row["next_attempt_at"] for row in _runs(client)] == [None, None]
        schedules._round(client, seconds=2701)
        _wait_for(lambda: len(schedules._tasks(client)) == 3 and schedules._tasks(client)[-1]["status"] == "review")
        assert _read(client, old)["status"] == "open" and len(calls) == 3
