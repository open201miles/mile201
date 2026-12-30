"""Shared foreground and worker model turns, using a local fixture only."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_agent_runs import (
    AGENTS,
    BLUEPRINTS,
    TASKS,
    _agent,
    _app,
    _finished,
    _model_busy,
    _start,
    _task,
    _task_now,
    device_headers,
    local_client,
    model_server,
)
from test_agent_runs import workspace as workspace
from test_gui_chat import CHAT, CHAT_ID


def _phase(client, url, phase):
    for _ in range(120):
        value = client.get(url).json()["execution"]
        if value.get("model_phase") == phase:
            assert value["state"] == "running" and not value["terminal"]
            return value["generation"]
        if value["terminal"]:
            break
        time.sleep(0.025)
    raise AssertionError((phase, value))


def _assert_views(client, url, generation, phase):
    assert _phase(client, url, phase) == generation
    latest = client.get(AGENTS).json()["agents"][0]["last_run"]
    summary = client.get("/api/agent-studio/runs").json()["runs"][0]
    assert latest["generation"] == summary["run"] == generation
    assert latest["model_phase"] == summary["model_phase"] == phase
    assert latest["state"] == summary["state"] == "running"


@pytest.mark.parametrize("change", ["resume", "stop", "edit", "handoff"])
def test_worker_waits_for_chat_and_rechecks_the_claim(workspace, change, monkeypatch):
    import threading

    from mile201 import agent_runs

    # Hold the admitted worker until the same generation has been seen in all three views.
    accepted, finish = threading.Event(), threading.Event()
    real = agent_runs.ask_model

    async def hold(*args, **kwargs):
        accepted.set()
        while not finish.is_set():
            await asyncio.sleep(0.01)
        return await real(*args, **kwargs)

    monkeypatch.setattr(agent_runs, "ask_model", hold)
    with model_server() as (config, calls, release), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner)
        task = _task(client, owner, "Worker", f"system-blueprint-{agent}")
        with ThreadPoolExecutor(1) as pool:
            chat = pool.submit(client.post, CHAT, json={"chat_id": CHAT_ID, "prompt": "HANG foreground"})
            try:
                _model_busy(calls, 1)
                started = _start(client, owner, agent)
                generation = started.json()["execution"]["generation"]
                url = f"{BLUEPRINTS}/{agent}/runs/{generation}"
                _assert_views(client, url, generation, "waiting")
                assert not accepted.is_set() and len(calls) == 1
                assert _start(client, owner, agent).json()["execution"]["generation"] == generation
                if change == "stop":
                    assert client.post(url + "/stop").json()["execution"]["state"] == "interrupted"
                if change in ("edit", "handoff"):
                    edit = {"title": "Changed instruction"} if change == "edit" else {
                        "assignee": "Operator", "assignee_kind": "text", "status": "open",
                    }
                    saved = client.patch(f"{TASKS}/{task}", json=edit).json()["task"]
                release.set()
                assert chat.result(5).status_code == 200
                if change == "resume":
                    assert accepted.wait(5)
                    _assert_views(client, url, generation, "resumed")
            finally:
                release.set()
                finish.set()
        result = _finished(client, owner, agent, started)["execution"]
        assert result["generation"] == generation and "model_phase" not in result
        current = _task_now(client, task)
        if change == "resume":
            assert result["state"] == "completed" and current["status"] == "review"
            assert len(calls) == 2 and calls[-1]["messages"][-1]["content"] == "Worker"
        else:
            assert not accepted.is_set() and len(calls) == 1
            if change == "stop":
                assert result["error_code"] == "agent_run_stopped" and current["status"] == "open"
            else:
                assert result["state"] == "blocked" and result["error_code"] == "agent_run_task_changed"
                if change == "handoff":
                    assert current["version"] == saved["version"] and current["assignee"] == "Operator"
                else:
                    assert current["title"] == "Changed instruction" and current["status"] == "blocked"
                    assert current["description"] == saved["description"]
        assert len(client.get("/api/agent-studio/runs").json()["runs"]) == 1

@pytest.mark.parametrize("revoke", [False, True])
def test_foreground_waits_at_a_live_provider_call_and_rechecks_device(workspace, monkeypatch, revoke):
    import threading

    from mile201.model_turns import ModelTurns

    joined = threading.Event()
    real = ModelTurns._join

    def track(self, active, generation):
        turn = real(self, active, generation)
        if generation is None and turn.waited:
            joined.set()
        return turn

    monkeypatch.setattr(ModelTurns, "_join", track)
    with model_server() as (config, calls, release), local_client(_app(workspace, config)) as client:
        owner, peer = device_headers(client), device_headers(client)
        agent = _agent(client, owner)
        _task(client, owner, "HANG current worker", f"system-blueprint-{agent}")
        started = _start(client, owner, agent)
        _model_busy(calls, 1)
        with ThreadPoolExecutor(1) as pool:
            chat = pool.submit(client.post, CHAT, headers=peer, json={"chat_id": CHAT_ID, "prompt": "Question"})
            try:
                assert joined.wait(4)
                assert not chat.done() and len(calls) == 1
                if revoke:
                    assert client.post("/api/device-auth/logout", headers=peer).status_code == 204
            finally:
                release.set()
            assert chat.result(8).status_code == (401 if revoke else 200)
        assert _finished(client, owner, agent, started)["execution"]["state"] == "completed"
        assert len(calls) == (1 if revoke else 2)
        if not revoke:
            assert all("HANG" not in msg["content"] for msg in calls[-1]["messages"])
            assert calls[-1]["messages"][-1]["content"] == "Question"


@pytest.mark.parametrize("handoff", [False, True])
def test_queue_deadline_preserves_changed_assignment_and_never_automatically_replays(workspace, monkeypatch, handoff):
    from mile201 import agent_runs

    monkeypatch.setattr(agent_runs, "RUN_TIMEOUT_SECONDS", 2.0)
    with model_server() as (config, calls, release), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner)
        task = _task(client, owner, "Bounded worker", f"system-blueprint-{agent}")
        with ThreadPoolExecutor(1) as pool:
            chat = pool.submit(client.post, CHAT, json={"chat_id": CHAT_ID, "prompt": "HANG chat"})
            try:
                _model_busy(calls, 1)
                started = _start(client, owner, agent)
                generation = started.json()["execution"]["generation"]
                url = f"{BLUEPRINTS}/{agent}/runs/{generation}"
                assert _phase(client, url, "waiting") == generation
                if handoff:
                    moved = client.patch(f"{TASKS}/{task}", json={
                        "assignee": "Operator", "assignee_kind": "text", "status": "open",
                    }).json()["task"]
                result = _finished(client, owner, agent, started)["execution"]
                assert result["state"] == "blocked" and result["error_code"] == "agent_run_model_wait_timeout"
                assert not client.get("/api/agent-studio/runs").json()["runs"][0]["next_attempt_at"]
            finally:
                release.set()
            assert chat.result(8).status_code == 200 and len(calls) == 1
        current = _task_now(client, task)
        if handoff:
            assert current["version"] == moved["version"] and current["description"] == moved["description"]
        else:
            assert current["status"] == "blocked" and not current["description"]
