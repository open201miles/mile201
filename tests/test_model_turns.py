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

    def track(self, active, generation, category="background"):
        turn = real(self, active, generation, category)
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


@pytest.mark.parametrize("waiting", ["chat", "agent"])
@pytest.mark.parametrize("restore", [False, True])
def test_waiting_cannot_use_reset_provider(workspace, monkeypatch, waiting, restore):
    import threading

    from mile201 import gui_chat
    from mile201.model_turns import ModelTurns

    joined = threading.Event()
    real = ModelTurns._join

    def track(self, active, generation, category="background"):
        turn = real(self, active, generation, category)
        if turn.waited:
            joined.set()
        return turn

    monkeypatch.setattr(ModelTurns, "_join", track)
    with model_server() as (config, calls, release), local_client(_app(workspace, None)) as client:
        monkeypatch.setitem(gui_chat.DEFAULT_URLS, "ollama", config.base_url)
        monkeypatch.setitem(gui_chat.DEFAULT_URLS, "lmstudio", "http://127.0.0.1:9/v1")
        owner = device_headers(client)
        client.headers.update(owner)
        url = "/api/chat-provider"
        choice = {"backend": "ollama", "model": "test-model"}
        assert client.put(url, json=choice).json()["available"]
        agent = _agent(client, owner)
        task = _task(client, owner, "Worker" if waiting == "agent" else "HANG current worker", f"system-blueprint-{agent}")
        with ThreadPoolExecutor(1) as pool:
            try:
                if waiting == "chat":
                    started = _start(client, owner, agent)
                    _model_busy(calls, 1)
                    chat = pool.submit(client.post, CHAT, json={"chat_id": CHAT_ID, "prompt": "Queued"})
                else:
                    chat = pool.submit(client.post, CHAT, json={"chat_id": CHAT_ID, "prompt": "HANG foreground"})
                    _model_busy(calls, 1)
                    started = _start(client, owner, agent)
                assert joined.wait(4) and len(calls) == 1
                assert client.delete(url).json()["selected"] is None
                if restore:
                    assert client.put(url, json=choice).json()["available"]
            finally:
                release.set()
            reply = chat.result(8)
        run = _finished(client, owner, agent, started)["execution"]
        assert len(calls) == 1
        if waiting == "chat":
            assert run["state"] == "completed"
            assert reply.status_code == (409 if restore else 503)
            assert reply.json()["detail"] == ("gui_chat_binding_changed" if restore else "gui_chat_provider_not_configured")
        else:
            assert reply.status_code == 200 and run["state"] == "blocked"
            assert run["error_code"] == "agent_run_model_wait_unavailable"
            assert _task_now(client, task)["status"] == "blocked"


def test_stop_while_queued_leaves_a_handoff_in_progress(workspace):
    with model_server() as (config, calls, release), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner)
        task = _task(client, owner, "Worker", f"system-blueprint-{agent}")
        with ThreadPoolExecutor(1) as pool:
            try:
                chat = pool.submit(client.post, CHAT, json={"chat_id": CHAT_ID, "prompt": "HANG foreground"})
                _model_busy(calls, 1)
                started = _start(client, owner, agent)
                generation = started.json()["execution"]["generation"]
                url = f"{BLUEPRINTS}/{agent}/runs/{generation}"
                assert _phase(client, url, "waiting") == generation
                saved = client.patch(f"{TASKS}/{task}", json={"assignee": "Operator", "assignee_kind": "text"}).json()["task"]
                assert saved["status"] == "in_progress"
                assert client.post(url + "/stop").json()["execution"]["state"] == "interrupted"
            finally:
                release.set()
            assert chat.result(8).status_code == 200
        assert len(calls) == 1
        current = _task_now(client, task)
        for key in ("version", "status", "assignee", "metadata", "description", "updated_at"):
            assert current[key] == saved[key]


@pytest.mark.parametrize("reset", [False, True])
def test_history_compaction_yields_between_calls_and_rechecks_provider(workspace, monkeypatch, reset):
    import threading

    from miles201_chat import ChatRuntime

    from mile201 import gui_chat
    from mile201.model_turns import ModelTurns

    # Short history, same summarization and HTTP path as a long conversation.
    monkeypatch.setattr(ChatRuntime, "MAX_MESSAGES", 6)
    summarizing, other_waiting, advance = threading.Event(), threading.Event(), threading.Event()
    real_chat, real_join = gui_chat.LoopbackModel.chat, ModelTurns._join

    def track(self, active, generation, category="background"):
        turn = real_join(self, active, generation, category)
        if turn.waited:
            other_waiting.set()
        return turn

    async def hold_summary(self, messages, *args, **kwargs):
        if len(messages) == 2 and "User: first" in messages[-1]["content"]:
            summarizing.set()
            assert await asyncio.to_thread(advance.wait, 8)
        return await real_chat(self, messages, *args, **kwargs)

    monkeypatch.setattr(ModelTurns, "_join", track)
    monkeypatch.setattr(gui_chat.LoopbackModel, "chat", hold_summary)
    with model_server() as (config, calls, _), local_client(_app(workspace, None)) as client:
        monkeypatch.setitem(gui_chat.DEFAULT_URLS, "ollama", config.base_url)
        monkeypatch.setitem(gui_chat.DEFAULT_URLS, "lmstudio", "http://127.0.0.1:9/v1")
        client.headers.update(device_headers(client))
        url = "/api/chat-provider"
        assert client.put(url, json={"backend": "ollama", "model": "test-model"}).json()["available"]
        for prompt in ("first", "second", "third"):
            assert client.post(CHAT, json={"chat_id": CHAT_ID, "prompt": prompt}).status_code == 200
        other_id = "slot:buddha_chat:" + "7" * 32
        assert CHAT_ID != other_id
        with ThreadPoolExecutor(2) as pool:
            try:
                current = pool.submit(client.post, CHAT, json={"chat_id": CHAT_ID, "prompt": "fourth"})
                assert summarizing.wait(5)
                second = pool.submit(client.post, CHAT, json={"chat_id": other_id, "prompt": "other"})
                assert other_waiting.wait(5)
                if reset:
                    assert client.delete(url).json()["selected"] is None
            finally:
                advance.set()
            one, two = current.result(8), second.result(8)
        observed = [body["messages"][-1]["content"] for body in calls[4:]]
        assert observed == ([] if reset else ["other", "fourth"])
        assert one.status_code == two.status_code == (503 if reset else 200)
        if not reset:
            assert "first" not in str(calls[4]["messages"])
            assert "other" not in str(calls[5]["messages"])
            assert "third" in str(calls[5]["messages"])

def test_slow_save_serializes_only_the_same_conversation(workspace, monkeypatch):
    import threading

    from mile201 import gui_chat

    saving, queued, proceed = threading.Event(), threading.Event(), threading.Event()
    real_save = gui_chat.Mile201DB.save_gui_chat_turn
    real_key = gui_chat.device_session_id

    def hold_save(db, stored_id, sequence, binding, prompt, answer):
        if prompt == "First":
            saving.set()
            assert proceed.wait(10)
        return real_save(db, stored_id, sequence, binding, prompt, answer)

    def session_key(request, chat_id):
        if chat_id == CHAT_ID and saving.is_set():
            queued.set()
        return real_key(request, chat_id)

    monkeypatch.setattr(gui_chat.Mile201DB, "save_gui_chat_turn", hold_save)
    monkeypatch.setattr(gui_chat, "device_session_id", session_key)
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        client.headers.update(device_headers(client))
        other = "slot:buddha_chat:" + "6" * 32
        assert CHAT_ID != other
        with ThreadPoolExecutor(3) as pool:
            try:
                first = pool.submit(client.post, CHAT, json={"chat_id": CHAT_ID, "prompt": "First"})
                assert saving.wait(5)
                second = pool.submit(client.post, CHAT, json={"chat_id": CHAT_ID, "prompt": "Second"})
                assert queued.wait(5)
                peer = pool.submit(client.post, CHAT, json={"chat_id": other, "prompt": "Unrelated"})
                assert peer.result(5).status_code == 200 and not second.done()
                assert len(calls) == 2 and "First" not in str(calls[1]["messages"])
            finally:
                proceed.set()
            assert first.result(8).status_code == second.result(8).status_code == 200
        assert len(calls) == 3
        assert [x["content"] for x in calls[-1]["messages"][-3:]] == ["First", "Antwort auf: First", "Second"]
