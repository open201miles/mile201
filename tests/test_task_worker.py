import asyncio
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_agent_profiles import AGENTS, CONFIG, _setup
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload

from mile201 import routines
from mile201.adapters import AdapterRegistry
from mile201.app import create_app

OPEN = routines.Routines.open


@pytest.fixture
def worker_host(tmp_path, monkeypatch):
    monkeypatch.setattr(routines.Routines, "open", lambda _self: None)  # The tests say when a round runs.
    calls = []
    release = threading.Event()

    class ChatStore:
        def __init__(self, path):
            assert path == ":memory:"

        def replace(self, _chat_id, history):
            assert not history

        def close(self):
            pass

    class ChatRuntime:
        MAX_CONTEXT_CHARS = 32_000
        MAX_MESSAGE_CHARS = 16_000

        def __init__(self, _provider, *, system_prompt, store, max_tool_rounds):
            assert max_tool_rounds == 0
            self.persona = system_prompt

        async def process_result(self, prompt, _chat_id):
            calls.append((self.persona, prompt))
            if prompt == "Wait":
                while not release.is_set():
                    await asyncio.sleep(0.01)
            return SimpleNamespace(ok=prompt != "Fail", status="failed", answer=f"Result for {prompt}")

    def app():
        adapters = AdapterRegistry(specs=())
        chat = SimpleNamespace(ChatRuntime=ChatRuntime, SQLiteChatStore=ChatStore)
        monkeypatch.setattr(adapters, "get_loaded_module", lambda name: chat if name == "201miles-chat" else None)
        return create_app(workspace=tmp_path, adapters=adapters, gui_chat_config=CONFIG)

    yield app, calls, release
    release.set()


def _agent(client, **execution):
    payload = _payload(persona_role="task_worker", persona_prompt="Summarize the assigned task.")
    payload.pop("module_role_origin")
    saved = client.post(BLUEPRINTS, json=payload)
    assert saved.status_code == 200
    agent = saved.json()["id"]
    assert _setup(client, None, agent, **execution).status_code == 200
    return agent


def _task(client, title, *, assignee="review-documentation", **fields):
    response = client.post("/api/tasks", json={"title": title, "assignee": assignee, **fields})
    assert response.status_code == 201
    return response.json()["task"]["id"]


def _read(client, task):
    return client.get(f"/api/tasks/{task}").json()["task"]


def _round(client):
    background = client.app.state.routines
    background.runs.work_once(background._closed)


def _wait_for(check):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.02)
    pytest.fail("Background run did not reach the expected state")


def _run(client, agent, task, *, state):
    def settled():
        last = client.get(AGENTS).json()["agents"][0]["last_run"]
        return last if last and last["task_id"] == task and last["state"] == state else None

    generation = _wait_for(settled)["generation"]
    return client.get(f"{BLUEPRINTS}/{agent}/runs/{generation}").json()


def test_worker_opt_in_keeps_unassigned_and_wrong_assignee_idle(worker_host):
    app, calls, _ = worker_host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client)
        task = _task(client, "Assigned")
        others = [_task(client, "Unassigned", assignee=""), _task(client, "Someone else's", assignee="other")]
        before = [_read(client, task_id) for task_id in [task, *others]]
        assert client.get(AGENTS).json()["agents"][0]["auto_work"] is False
        _round(client)
        assert [_read(client, task_id) for task_id in [task, *others]] == before and not calls

        for invalid in ("true", 1, None):
            assert _setup(client, None, agent, auto_work=invalid).status_code == 422
        peer = device_headers(client)
        assert _setup(client, peer, agent, auto_work=True).status_code == 404
        assert _setup(client, None, agent, auto_work=True).json()["auto_work"] is True
        assert _setup(client, None, agent).json()["auto_work"] is True
        _round(client)
        run = _run(client, agent, task, state="completed")
        assert _read(client, task)["status"] == "review"
        assert _read(client, task)["description"].endswith(run["result"])
        assert [_read(client, task_id) for task_id in others] == before[1:]
        assert calls == [("Summarize the assigned task.", "Assigned")]


@pytest.mark.parametrize(("previous", "execution", "enabled"), [
    (True, {}, False),
    (True, {"auto_work": False}, False),
    (False, {"auto_work": True}, True),
])
def test_worker_opt_in_is_bound_to_the_role_revision(worker_host, previous, execution, enabled):
    app, calls, _ = worker_host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=previous)
        edit = _payload(expected_version=1, module_role_origin=None, persona_role="task_worker",
                        persona_prompt="Review the assigned task.")
        assert client.post(BLUEPRINTS, json=edit).json()["version"] == 2
        assert client.get(AGENTS).json()["agents"][0]["auto_work"] is previous

        updated = _setup(client, None, agent, expected=2, **execution).json()
        task = _task(client, "Assigned", assignee=f"system-blueprint-{agent}")
        before = _read(client, task)
        _round(client)
        if enabled:
            _run(client, agent, task, state="completed")
            assert _read(client, task)["status"] == "review"
            assert calls == [("Review the assigned task.", "Assigned")]
        else:
            assert _read(client, task) == before and not calls
        assert updated["auto_work"] is enabled
        assert _setup(client, None, agent, expected=2).json()["auto_work"] is enabled


@pytest.mark.parametrize("damaged_works", [False, True])
def test_a_damaged_agent_does_not_stop_the_others(worker_host, damaged_works):
    app, _, _ = worker_host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        payload = _payload(name="damaged", title="Damaged", persona_role="task_worker", persona_prompt="Work.")
        payload.pop("module_role_origin")
        damaged = client.post(BLUEPRINTS, json=payload).json()["id"]
        assert _setup(client, None, damaged, auto_work=damaged_works).status_code == 200
        with client.app.state.routines.runs.db._connect() as conn:
            conn.execute("UPDATE device_blueprint_revisions SET snapshot_sha256='wrong' WHERE blueprint_id=?", (damaged,))
        broken = _task(client, "Never", assignee=f"system-blueprint-{damaged}", priority="critical")
        task = _task(client, "Assigned", assignee=f"system-blueprint-{agent}")
        _round(client)
        _wait_for(lambda: _read(client, task)["status"] == "review")
        assert _read(client, broken)["status"] == "open"


def test_only_the_workspace_owner_can_start_manually(worker_host):
    app, calls, _ = worker_host
    with local_client(app()) as first:
        owner = device_headers(first)
        first.headers.update(owner)
        agent = _agent(first)
        task = _task(first, "Next")
        payload = {"expected_version": 1, "configuration_version": first.get(AGENTS).json()["configuration_version"],
                   "start_request_id": "r" * 32}
        with local_client(app()) as second:
            refused = second.post(f"{BLUEPRINTS}/{agent}/start", headers=owner, json=payload)
            assert refused.status_code == 409
            assert refused.json()["detail"].startswith("agent_run_workspace_busy")
            assert _read(first, task)["status"] == "open"
            assert not calls
            assert first.post(f"{BLUEPRINTS}/{agent}/start", json=payload).status_code == 200
            _run(first, agent, task, state="completed")
            # A replay is an existing receipt, not another claim.
            assert second.post(f"{BLUEPRINTS}/{agent}/start", headers=owner, json=payload).status_code == 200
            assert len(calls) == 1
            first.app.state.routines.runs.close()
            _wait_for(lambda: second.app.state.routines.runs.holds_workspace)
            later = _task(first, "Later")
            second.headers.update(owner)
            payload["start_request_id"] = "t" * 32
            assert second.post(f"{BLUEPRINTS}/{agent}/start", json=payload).status_code == 200
            _run(second, agent, later, state="completed")
            assert [prompt for _, prompt in calls] == ["Next", "Later"]


@pytest.mark.parametrize("changed", ["profile", "task"])
def test_worker_discards_stale_selection_after_large_scan(worker_host, monkeypatch, changed):
    app, calls, _ = worker_host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        task = _task(client, "Next")
        runs = client.app.state.routines.runs
        with runs.db._connect() as seed:
            seed.executemany(
                """INSERT INTO tasks(title, assignee, created_at, updated_at) VALUES (?, 'elsewhere', '2026', '2026')""",
                ((str(i),) for i in range(5000)),
            )
        select = runs.next_tasks

        def change_during_scan(conn, agents, **options):
            selected = select(conn, agents, **options)
            assert selected[agent]["id"] == task
            with runs.db._connect(timeout=0) as writer:
                if changed == "profile":
                    writer.execute("UPDATE device_agent_profiles SET auto_work=0 WHERE blueprint_id=?", (agent,))
                else:
                    writer.execute("UPDATE tasks SET title='Edited', version=version+1 WHERE id=?", (task,))
            return selected

        with monkeypatch.context() as patch:
            patch.setattr(runs, "next_tasks", change_during_scan)
            _round(client)
        assert _read(client, task)["status"] == "open"
        with runs.store.transaction() as conn:
            assert not conn.execute("SELECT 1 FROM device_agent_runs").fetchone()
        assert not calls
        _round(client)
        if changed == "profile":
            assert not calls and _read(client, task)["status"] == "open"
        else:
            _run(client, agent, task, state="completed")
            assert [prompt for _, prompt in calls] == ["Edited"]


@pytest.mark.parametrize("outcome", [
    "manual_close", "manual_release", "worker_close", "worker_disconnect", "worker_cancel", "worker_busy",
])
def test_claim_rollback_before_commit(worker_host, monkeypatch, outcome):
    app, calls, _ = worker_host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        task = _task(client, "Next")
        runs = client.app.state.routines.runs
        claim = runs._claim_run

        def interrupt(conn, *args, cause):
            expected = "manual" if outcome.startswith("manual_") else "automatic"
            assert json.loads(cause) == {"kind": expected}
            run = claim(conn, *args, cause=cause)
            if outcome == "worker_busy":
                raise sqlite3.OperationalError("database is locked")
            if outcome == "manual_release":
                runs._host.rollback()  # The connection still exists, but its exclusive transaction ended.
            elif outcome == "worker_disconnect":
                runs._host.close()
            elif outcome == "worker_cancel":
                client.app.state.routines._closed.set()
            else:
                runs.close()
            return run

        monkeypatch.setattr(runs, "_claim_run", interrupt)
        if outcome.startswith("manual_"):
            response = client.post(f"{BLUEPRINTS}/{agent}/start", json={
                "expected_version": 1, "configuration_version": client.get(AGENTS).json()["configuration_version"],
                "start_request_id": "s" * 32,
            })
            assert response.status_code == 409
            assert response.json()["detail"].startswith("agent_run_workspace_busy")
        else:
            _round(client)
        assert _read(client, task)["status"] == "open"
        with runs.store.transaction() as conn:
            assert not conn.execute("SELECT 1 FROM device_agent_runs").fetchone()
        assert not calls


def test_worker_claim_is_atomic_and_disable_stops_new_claims(worker_host):
    app, calls, release = worker_host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client, auto_work=True)
        first = _task(client, "Wait", priority="critical")
        second = _task(client, "Next")
        gate = threading.Barrier(2)

        def compete():
            gate.wait(timeout=5)
            _round(client)

        with ThreadPoolExecutor(max_workers=2) as competing:
            claims = [competing.submit(compete) for _ in range(2)]
            for claim in claims:
                claim.result(timeout=10)
        _wait_for(lambda: calls)
        assert len(calls) == 1
        assert (_read(client, first)["status"], _read(client, first)["version"]) == ("in_progress", 2)
        assert _read(client, second)["status"] == "open"

        assert _setup(client, None, agent, auto_work=False).json()["auto_work"] is False
        release.set()
        _run(client, agent, first, state="completed")
        _round(client)
        assert len(calls) == 1 and _read(client, second)["status"] == "open"


def test_worker_obeys_priority_and_age_and_goes_on_after_a_failure(worker_host, monkeypatch):
    app, calls, _ = worker_host
    monkeypatch.setattr(routines.Routines, "open", OPEN)
    monkeypatch.setattr(routines, "POLL_SECONDS", 0.05)
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        agent = _agent(client)
        low = _task(client, "Low", priority="low")
        normal = _task(client, "Normal")
        high_older = _task(client, "High older", priority="high")
        high_newer = _task(client, "High newer", priority="high")
        failed = _task(client, "Fail", assignee=f"system-blueprint-{agent}", priority="critical")
        assert _setup(client, None, agent, auto_work=True).status_code == 200
        # Observe each invocation in order. Polling the complete agent snapshot during
        # five consecutive runs contends with the worker for the same database.
        expected = ["Fail", "High older", "High newer", "Normal", "Low"]
        for index, prompt in enumerate(expected):
            _wait_for(lambda i=index: len(calls) > i)
            assert calls[index][1] == prompt
        _run(client, agent, low, state="completed")
        assert [prompt for _, prompt in calls] == expected
        assert [_read(client, task)["status"] for task in (high_older, high_newer, normal, low)] == ["review"] * 4
        task = _read(client, failed)
        assert task["status"] == "open"  # Its next attempt comes after a pause. See test_agent_retries.py.
        note = task["metadata"]["agent_run"]
        assert note["error_code"] == "agent_run_model_failed" and note["reason"]
        assert client.get(f"{BLUEPRINTS}/{agent}/runs/{note['run']}").json()["result"] == note["reason"]


def test_worker_restart_recovers_dead_run_without_an_immediate_retry(worker_host):
    app, calls, release = worker_host
    with local_client(app()) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, auto_work=True)
        interrupted = _task(client, "Wait")
        queued = _task(client, "Later")
        _round(client)
        _wait_for(lambda: calls)
        previous = _run(client, agent, interrupted, state="running")["execution"]["generation"]
        background = client.app.state.routines
    background.runs.work_once(background._closed)

    with local_client(app()) as restarted:
        restarted.headers.update(owner)
        assert restarted.get(AGENTS).json()["agents"][0]["auto_work"] is True
        assert _read(restarted, interrupted)["status"] == "open"
        run = restarted.get(f"{BLUEPRINTS}/{agent}/runs/{previous}").json()
        assert run["execution"]["error_code"] == "agent_run_interrupted"
        _round(restarted)
        _run(restarted, agent, queued, state="completed")
        release.set()
        _round(restarted)
        assert [prompt for _, prompt in calls] == ["Wait", "Later"]
        assert _read(restarted, interrupted)["status"] == "open"
