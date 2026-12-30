import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_agent_profiles import AGENTS, _setup
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_roles import MODULE, _git, _module

import mile201.agent_runs as agent_runs
from mile201 import gui_chat
from mile201.agent_runs import AgentRuns
from mile201.app import create_app
from mile201.db import Mile201DB
from mile201.gui_chat import GuiChatConfig

pytest.importorskip("miles201_chat")

TASKS = "/api/tasks"
LIMIT = 20_000


@contextmanager
def model_server():
    """A local model that answers by the words in the prompt. HANG waits until `release` is set."""
    calls, release = [], threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def respond(self, code, document):
            payload = json.dumps(document).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self.respond(200, {"data": [{"id": "test-model"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = body["messages"][-1]["content"]
            calls.append(body)
            if "HANG" in prompt:
                release.wait(30)
            message = {"content": f"Antwort auf: {prompt[:30]}"}
            if "TOOLS" in prompt:
                message["tool_calls"] = [{"type": "function"}]
            if "EMPTY" in prompt:
                message["content"] = " "
            if "LONG" in prompt:
                message["content"] = "x" * 30_000
            self.respond(503 if "DEAD" in prompt else 200, {"choices": [{"message": message}]})

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True  # A hung handler must not hold up closing the server.
    # Poll the fixture's shutdown flag promptly after each isolated case.
    # This leaves all model response, stop and claim deadlines unchanged.
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield GuiChatConfig(f"http://127.0.0.1:{server.server_port}/v1", "test-model"), calls, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def _app(workspace, config):
    commit = _git(workspace / "modules" / MODULE, "rev-parse", "HEAD")
    return create_app(workspace=workspace, gui_chat_config=config, role_module_pins=(f"{MODULE}={commit}",))


@pytest.fixture
def workspace(tmp_path):
    _module(tmp_path)
    return tmp_path


def _agent(client, headers, *, name="review-documentation", title="Review documentation", role="task_worker"):
    saved = client.post(BLUEPRINTS, headers=headers, json=_payload(name=name, title=title, persona_role=role)).json()
    assert _setup(client, headers, saved["id"]).status_code == 200
    return saved["id"]


def _task(client, headers, title, assignee, **fields):
    created = client.post(TASKS, headers=headers, json={"title": title, "assignee": assignee, **fields})
    assert created.status_code == 201
    return created.json()["task"]["id"]


def _start(client, headers, blueprint_id, request_id="r" * 32, *, version=1):
    configuration = client.get(AGENTS, headers=headers).json()["configuration_version"]
    return client.post(f"{BLUEPRINTS}/{blueprint_id}/start", headers=headers, json={
        "expected_version": version, "configuration_version": configuration, "start_request_id": request_id,
    })


def _finished(client, headers, blueprint_id, started):
    execution = started.json()["execution"]
    url = f"{BLUEPRINTS}/{blueprint_id}/runs/{execution['generation']}"
    for _ in range(200):
        run = client.get(url, headers=headers).json()
        if run["execution"]["terminal"]:
            return run
        time.sleep(0.05)
    raise AssertionError("run did not end")


def _model_busy(calls, count):
    """Wait until the model has received `count` requests: the run has read its task by then."""
    for _ in range(400):
        if len(calls) >= count:
            return
        time.sleep(0.05)
    raise AssertionError("the model got no request")


def _task_now(client, task_id):
    return client.get(f"{TASKS}/{task_id}").json()["task"]


def test_agent_takes_its_most_urgent_oldest_task_and_leaves_the_result_for_review(workspace):
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner, peer = device_headers(client), device_headers(client)
            client.headers.update(owner)  # Tasks are read with the owner's credential.
            agent = _agent(client, owner)
            listed, = client.get(AGENTS, headers=owner).json()["agents"]
            assert (listed["runtime_verified"], listed["running"], listed["enabled"], listed["deletable"]) == (True, False, True, True)
            assert client.get(AGENTS, headers=owner).json()["runtime_verified"] is True

            quiet = _task(client, owner, "Quiet", "system-blueprint-%d" % agent, priority="low")
            urgent = _task(client, owner, "Urgent", "  REVIEW documentation ", priority="high", description="Do it.")
            second = _task(client, owner, "Second", "review-documentation", priority="high")
            other, unassigned = _task(client, owner, "Other", "someone"), _task(client, owner, "None", "")
            done = _task(client, owner, "Done", "review-documentation", status="done", priority="critical")

            assert _start(client, owner, agent, version=2).status_code == 409  # Stale role version.
            assert client.post(f"{BLUEPRINTS}/{agent}/start", headers=owner, json={
                "expected_version": 1, "configuration_version": "stale", "start_request_id": "s" * 32}).status_code == 409
            assert _start(client, peer, agent).status_code == 404
            assert calls == []

            started = _start(client, owner, agent)
            execution = started.json()["execution"]
            assert started.status_code == 200 and started.json()["runtime_verified"] is True
            assert execution["worker_id"] == f"system-blueprint-{agent}" and execution["start_request_id"] == "r" * 32
            assert len(execution["service_instance"]) == len(execution["generation"]) == 32
            assert execution["task_id"] == urgent and execution["worker_thread_started"] is True

            run = _finished(client, owner, agent, started)
            assert run["execution"]["state"] == "completed" and run["result"].startswith("Antwort auf: Urgent")
            task = _task_now(client, urgent)
            assert task["status"] == "review" and task["description"].startswith("Do it.\n\n--- Review documentation")
            assert task["description"].endswith(run["result"]) and task["metadata"]["agent_run"]["state"] == "completed"
            system, user = calls[0]["messages"][0], calls[0]["messages"][-1]
            assert "tools" not in calls[0] and "Review the explicit fixture" in system["content"]
            assert user["content"] == "Urgent\n\nDo it."

            # The same request never runs twice. Other devices cannot read the run.
            again = _start(client, owner, agent)
            assert again.json()["execution"]["generation"] == execution["generation"] and len(calls) == 1
            assert client.get(f"{BLUEPRINTS}/{agent}/runs/{execution['generation']}", headers=peer).status_code == 404
            assert client.get(f"{BLUEPRINTS}/{agent}/runs/{'0' * 32}", headers=owner).status_code == 404

            order = []
            for number in range(2):
                run = _finished(client, owner, agent, _start(client, owner, agent, f"{number}" * 32))
                order.append(run["execution"]["task_id"])
            assert order == [second, quiet]
            refused = _start(client, owner, agent, "z" * 32)
            assert refused.status_code == 409 and refused.json()["detail"].startswith("agent_run_no_task_assigned")
            assert "system-blueprint-%d" % agent in refused.json()["detail"]
            assert _task_now(client, other)["status"] == _task_now(client, unassigned)["status"] == "open"
            assert _task_now(client, done)["status"] == "done"
            endpoints = {(item["method"], item["path"]) for item in client.get("/api/gui/capabilities").json()["endpoints"]}
            assert ("POST", "/api/agent-studio/blueprints/{id}/start") in endpoints


def test_agent_refuses_to_start_when_it_may_not_run_or_the_name_is_shared(workspace):
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            assert _start(client, owner, 1).status_code == 404
            expert = _agent(client, owner, name="expert", title="Expert", role="unknown_role")
            listed, = client.get(AGENTS, headers=owner).json()["agents"]
            assert listed["runtime_verified"] is False and listed["enabled"] is False and listed["running"] is None
            assert listed["runtime_reason_code"] == "agent_run_role_not_permitted"
            _task(client, owner, "Work", "expert")
            assert _start(client, owner, expert).json()["detail"] == "agent_run_role_not_permitted"

            # Two agents with one title: the title names neither, the identifier still does.
            first = _agent(client, owner, name="first", title="Twin")
            second = _agent(client, owner, name="second", title="Twin")
            by_title, by_name = _task(client, owner, "By title", "twin"), _task(client, owner, "By name", "first")
            assert _start(client, owner, second).status_code == 409
            started = _start(client, owner, first, "a" * 32)
            assert started.json()["execution"]["task_id"] == by_name
            _finished(client, owner, first, started)
            assert _task_now(client, by_title)["status"] == "open" and len(calls) == 1

            device = client.get("/api/device-auth/me", headers=owner).json()["id"]
            assert client.app.state.db.revoke_device(device)
            started = client.post(f"{BLUEPRINTS}/{first}/start", headers=owner, json={
                "expected_version": 1, "configuration_version": "x", "start_request_id": "b" * 32})
            assert started.status_code == 401


@pytest.mark.parametrize("word, code", [
    ("TOOLS", "agent_run_model_requested_tools"), ("EMPTY", "agent_run_model_failed"), ("DEAD", "agent_run_model_failed"),
])
def test_agent_blocks_the_task_with_a_reason_and_keeps_its_text(workspace, word, code):
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            task = _task(client, owner, word, "review-documentation", description="Original text.")
            run = _finished(client, owner, agent, _start(client, owner, agent))
            assert run["execution"]["state"] == "blocked" and run["execution"]["error_code"] == code
            blocked = _task_now(client, task)
            assert blocked["status"] == "blocked" and blocked["description"].startswith("Original text.\n\n---")
            assert "Blockiert:" in blocked["description"] and blocked["metadata"]["agent_run"]["error_code"] == code


def test_agent_blocks_the_task_when_the_model_is_gone_or_too_slow(workspace, monkeypatch):
    with model_server() as (config, calls, release):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            monkeypatch.setattr(agent_runs, "RUN_TIMEOUT_SECONDS", 0.3)
            slow = _task(client, owner, "HANG", "review-documentation")
            run = _finished(client, owner, agent, _start(client, owner, agent))
            assert run["execution"]["error_code"] == "agent_run_timeout" and _task_now(client, slow)["status"] == "blocked"
            release.set()
    monkeypatch.setattr(agent_runs, "RUN_TIMEOUT_SECONDS", 300.0)
    dead = GuiChatConfig("http://127.0.0.1:9/v1", "test-model")  # Nothing listens there.
    with local_client(_app(workspace, dead)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner, name="gone", title="Gone")
        task = _task(client, owner, "Work", "gone", description="Keep me.")
        run = _finished(client, owner, agent, _start(client, owner, agent))
        assert run["execution"]["error_code"] == "agent_run_model_failed"
        assert _task_now(client, task)["status"] == "blocked" and _task_now(client, task)["description"].startswith("Keep me.")


def test_edits_during_a_run_survive_and_a_moved_task_keeps_its_status(workspace):
    with model_server() as (config, calls, release):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            edited = _task(client, owner, "HANG one", "review-documentation", description="Before.")
            started = _start(client, owner, agent)
            _model_busy(calls, 1)
            assert _task_now(client, edited)["status"] == "in_progress"
            patched = client.patch(f"{TASKS}/{edited}", headers=owner, json={"description": "Before. My edit.", "priority": "high"})
            assert patched.status_code == 200
            release.set()
            _finished(client, owner, agent, started)
            task = _task_now(client, edited)
            assert task["status"] == "review" and task["priority"] == "high"
            assert task["description"].startswith("Before. My edit.\n\n---") and "Antwort auf" in task["description"]

            release.clear()
            moved = _task(client, owner, "HANG two", "review-documentation")
            started = _start(client, owner, agent, "m" * 32)
            _model_busy(calls, 2)
            assert client.patch(f"{TASKS}/{moved}", headers=owner, json={"status": "cancelled"}).status_code == 200
            release.set()
            _finished(client, owner, agent, started)
            assert _task_now(client, moved)["status"] == "cancelled" and "Antwort auf" in _task_now(client, moved)["description"]

            # Edited to the limit meanwhile: there is no room for the result, so the text stays and the run keeps it.
            release.clear()
            grown = _task(client, owner, "HANG three", "review-documentation")
            started = _start(client, owner, agent, "g" * 32)
            _model_busy(calls, 3)
            assert client.patch(f"{TASKS}/{grown}", headers=owner, json={"description": "y" * LIMIT}).status_code == 200
            release.set()
            run = _finished(client, owner, agent, started)
            task = _task_now(client, grown)
            assert task["description"] == "y" * LIMIT and task["status"] == "review" and run["result"].startswith("Antwort auf")
            assert task["metadata"]["agent_run"]["result_cut"] is True


def test_the_result_never_cuts_the_task_text_and_the_task_stays_editable(workspace):
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            text = "LONG " + "a" * 15_000
            roomy = _task(client, owner, "Roomy", "review-documentation", description=text)
            run = _finished(client, owner, agent, _start(client, owner, agent))
            task = _task_now(client, roomy)
            assert len(run["result"]) == 30_000 and task["status"] == "review"
            assert task["description"].startswith(text) and len(task["description"]) == LIMIT
            assert "gekürzt" in task["description"] and task["metadata"]["agent_run"]["result_cut"] is True
            assert client.patch(f"{TASKS}/{roomy}", headers=owner, json={"description": task["description"]}).status_code == 200

            # A task the model cannot take whole is blocked, not shortened. Its text stays as it was.
            full = "LONG " + "b" * (LIMIT - 5)
            packed = _task(client, owner, "Packed", "review-documentation", description=full)
            run = _finished(client, owner, agent, _start(client, owner, agent, "p" * 32))
            task = _task_now(client, packed)
            assert run["execution"]["error_code"] == "agent_run_task_too_long" and len(calls) == 1
            assert task["description"] == full and task["status"] == "blocked"
            assert task["metadata"]["agent_run"]["reason"].startswith("Die Aufgabe ist für das Modell zu lang")
            assert client.patch(f"{TASKS}/{packed}", headers=owner, json={"description": full}).status_code == 200


def test_one_run_at_a_time_no_delete_meanwhile_and_a_dead_host_gives_the_task_back(workspace):
    with model_server() as (config, calls, release):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            hung = _task(client, owner, "HANG", "review-documentation", description="Mine.")
            queued = _task(client, owner, "Next", "review-documentation")
            started = _start(client, owner, agent)
            _model_busy(calls, 1)
            running, = client.get(AGENTS, headers=owner).json()["agents"]
            assert (running["running"], running["deletable"]) == (True, False)
            assert _start(client, owner, agent, "q" * 32).json()["detail"].startswith("agent_run_already_active")
            assert client.delete(f"{BLUEPRINTS}/{agent}?expected_version=1", headers=owner).json() == {"detail": "agent_run_active"}
            assert _task_now(client, hung)["status"] == "in_progress" and _task_now(client, queued)["status"] == "open"
            generation = started.json()["execution"]["generation"]
            began = time.monotonic()
        assert time.monotonic() - began < 15  # The hung model would hold it for 30 s. Leaving the host does not wait for the model.

        with local_client(_app(workspace, config)) as restarted:
            restarted.headers.update(owner)
            assert _task_now(restarted, hung)["status"] == "open"
            assert _task_now(restarted, hung)["description"] == "Mine."
            run = restarted.get(f"{BLUEPRINTS}/{agent}/runs/{generation}", headers=owner).json()
            assert run["execution"]["state"] == "interrupted" and run["execution"]["terminal"] is True
            assert run["execution"]["error_code"] == "agent_run_interrupted"
            listed, = restarted.get(AGENTS, headers=owner).json()["agents"]
            assert (listed["running"], listed["deletable"]) == (False, True)
            release.set()  # The old run answers late and must not touch the task any more.
            time.sleep(0.5)
            assert _task_now(restarted, hung)["status"] == "open" and _task_now(restarted, hung)["description"] == "Mine."
            assert restarted.delete(f"{BLUEPRINTS}/{agent}?expected_version=1", headers=owner).status_code == 200


def test_a_busy_database_does_not_keep_the_host_from_starting_and_the_dead_run_is_still_given_back(workspace):
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            agent = _agent(client, owner)
            hung = _task(client, owner, "HANG", "review-documentation")
            _start(client, owner, agent)
            _model_busy(calls, 1)
        app = _app(workspace, config)
        blocker = sqlite3.connect(app.state.db.path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        with local_client(app) as restarted:
            restarted.headers.update(owner)
            assert _task_now(restarted, hung)["status"] == "in_progress"
            blocker.execute("ROLLBACK")
            blocker.close()
            for _ in range(200):
                if _task_now(restarted, hung)["status"] == "open":
                    break
                time.sleep(0.1)
            assert _task_now(restarted, hung)["status"] == "open"


def test_the_agent_list_names_the_current_the_last_and_the_next_task_and_a_run_can_be_stopped(workspace):
    with model_server() as (config, calls, release):
        with local_client(_app(workspace, config)) as client:
            owner, peer = device_headers(client), device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)

            def listed():
                return client.get(AGENTS, headers=owner).json()["agents"][0]

            assert (listed()["last_run"], listed()["next_task"]) == (None, None)
            later = _task(client, owner, "Later", f"system-blueprint-{agent}")
            hung = _task(client, owner, "HANG first", "Review documentation", priority="high")
            assert listed()["next_task"] == {"id": hung, "title": "HANG first", "version": 1}
            generation = _start(client, owner, agent).json()["execution"]["generation"]
            _model_busy(calls, 1)
            assert (listed()["last_run"]["state"], listed()["last_run"]["task_title"]) == ("running", "HANG first")
            assert listed()["next_task"]["id"] == later

            stop = f"{BLUEPRINTS}/{agent}/runs/{generation}/stop"
            assert client.post(stop, headers=peer).status_code == 404
            stopped = client.post(stop, headers=owner).json()["execution"]
            assert (stopped["state"], stopped["error_code"], stopped["terminal"]) == ("interrupted", "agent_run_stopped", True)
            assert listed()["running"] is False and listed()["next_task"]["id"] == hung  # The task is open again.

            client.patch(f"{TASKS}/{hung}", headers=owner, json={"title": "First", "expected_version": _task_now(client, hung)["version"]})
            pending = _start(client, owner, agent, "s" * 32)
            for _ in range(80):
                if listed()["last_run"].get("model_phase") == "waiting":
                    break
                time.sleep(0.025)
            else:
                raise AssertionError("the new run did not wait for the stopped turn")
            assert len(calls) == 1
            release.set()  # The stopped run answers late: neither its task nor the list may change.
            second = _finished(client, owner, agent, pending)
            assert len(calls) == 2 and calls[-1]["messages"][-1]["content"] == "First"
            time.sleep(0.5)
            assert client.post(stop, headers=owner).json()["execution"]["error_code"] == "agent_run_stopped"
            assert _task_now(client, hung)["status"] == "review" and _task_now(client, hung)["description"].count("---") == 2
            last = listed()["last_run"]
            assert last["generation"] == second["execution"]["generation"]
            assert (last["state"], last["task_id"], last["task_status"]) == ("completed", hung, "review")


def test_agent_slots_cannot_be_written_through_the_slot_api(workspace):
    with model_server() as (config, _, _):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            refused = client.post("/api/slots", headers=owner, json={"slot_id": f"system-blueprint-{agent}", "updates": {"mode": "full"}})
            assert refused.status_code == 422 and refused.json()["detail"] == "agent_profile_slot_read_only"
            slot = client.get("/api/slots", headers=owner).json()["slots"][f"system-blueprint-{agent}"]
            assert (slot["mode"], slot["enabled"]) == ("safe", True)  # It can run here, so it is not shown as switched off.


def test_a_role_the_user_wrote_runs_without_any_module(tmp_path):
    with model_server() as (config, calls, _):
        with local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as client:  # No role module at all.
            owner = device_headers(client)
            client.headers.update(owner)
            own = _payload(name="mein-helfer", title="Mein Helfer", persona_role="task_worker",
                           persona_prompt="Antworte als Gedicht.")
            own.pop("module_role_origin")
            preview = client.post(f"{BLUEPRINTS.rsplit('/', 1)[0]}/synthesize-prompt", headers=owner, json={"blueprint": own})
            assert preview.json()["start_prompt"] == "Antworte als Gedicht."
            agent = client.post(BLUEPRINTS, headers=owner, json=own).json()["id"]
            saved = client.get(f"{BLUEPRINTS}/{agent}", headers=owner).json()
            assert saved["module_role_origin"] is None and saved["verified_module_role_source"] is None
            assert _setup(client, owner, agent).status_code == 200
            _task(client, owner, "Begrüße das Team", "Mein Helfer")
            assert _finished(client, owner, agent, _start(client, owner, agent))["execution"]["state"] == "completed"
            assert "Antworte als Gedicht." in json.dumps(calls, ensure_ascii=False)
            edited = client.post(BLUEPRINTS, headers=owner, json={**own, "title": "Dichter", "expected_version": 1})
            assert edited.status_code == 200 and edited.json()["version"] == 2


def test_a_second_host_leaves_a_running_agent_alone_until_the_first_host_is_gone(workspace):
    with model_server() as (config, calls, release):
        with local_client(_app(workspace, config)) as first:
            owner = device_headers(first)
            first.headers.update(owner)
            agent = _agent(first, owner)
            task = _task(first, owner, "HANG one", "review-documentation")
            started = _start(first, owner, agent)
            _model_busy(calls, 1)
            with local_client(_app(workspace, config)) as second:
                url = f"{BLUEPRINTS}/{agent}/runs/{started.json()['execution']['generation']}"
                assert second.get(url, headers=owner).json()["execution"]["state"] == "running"
            release.set()
            assert _finished(first, owner, agent, started)["execution"]["state"] == "completed"
            assert _task_now(first, task)["status"] == "review"

            release.clear()
            left = _task(first, owner, "HANG two", "review-documentation")
            started = _start(first, owner, agent, "l" * 32)
            _model_busy(calls, 2)
            waiting = local_client(_app(workspace, config))
            waiting.__enter__()
        try:  # The first host is gone now, so the one that waited gives the task back.
            assert _finished(waiting, owner, agent, started)["execution"]["state"] == "interrupted"
            assert waiting.get(f"{TASKS}/{left}", headers=owner).json()["task"]["status"] == "open"
        finally:
            waiting.__exit__(None, None, None)


def test_a_busy_database_at_the_end_delays_the_result_and_writes_it_once(workspace, monkeypatch):
    failures = {"update_task": 1, "_close": 1}

    def busy_once(owner, name):
        write = getattr(owner, name)

        def attempt(*args, **kwargs):
            if failures[name]:
                failures[name] -= 1
                raise sqlite3.OperationalError("database is locked")
            return write(*args, **kwargs)
        monkeypatch.setattr(owner, name, attempt)

    with model_server() as (config, _, _), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner)
        task = _task(client, owner, "Work", "review-documentation")
        busy_once(Mile201DB, "update_task")
        busy_once(AgentRuns, "_close")
        run = _finished(client, owner, agent, _start(client, owner, agent))
        assert run["execution"]["state"] == "completed" and failures == {"update_task": 0, "_close": 0}
        assert _task_now(client, task)["description"].count("Antwort auf") == 1


def test_the_run_decides_how_long_the_model_may_take(workspace, monkeypatch):
    timeouts, request = [], gui_chat._loopback_json

    async def record(*args, timeout, **kwargs):
        timeouts.append(timeout)
        return await request(*args, timeout=timeout, **kwargs)

    monkeypatch.setattr(gui_chat, "_loopback_json", record)
    monkeypatch.setattr(agent_runs, "RUN_TIMEOUT_SECONDS", 1.0)
    with model_server() as (config, _, _), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        agent = _agent(client, owner)
        _task(client, owner, "HANG", "review-documentation")
        run = _finished(client, owner, agent, _start(client, owner, agent))
        assert run["execution"]["error_code"] == "agent_run_timeout" and timeouts[-1] is None


def test_a_role_titled_like_another_agents_id_does_not_take_its_tasks(workspace):
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        owner, other = device_headers(client), device_headers(client)
        victim = _agent(client, owner)
        thief = _agent(client, other, name="thief", title=f"System-Blueprint-{victim}")
        _task(client, owner, "Mine", f"system-blueprint-{victim}")
        assert _start(client, other, thief).json()["detail"].startswith("agent_run_no_task_assigned")
        assert _start(client, owner, victim, "v" * 32).status_code == 200

def test_manual_start_claims_only_the_previewed_task_revision(workspace):
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            url = f"{BLUEPRINTS}/{agent}/start"
            assignee = f"system-blueprint-{agent}"
            first = _task(client, owner, "First", assignee, priority="low")
            core = client.get(AGENTS).json()
            body = {"expected_version": 1, "configuration_version": core["configuration_version"],
                    "start_request_id": "s" * 32, "expected_task_id": first, "expected_task_version": 1}
            urgent = _task(client, owner, "Urgent", assignee, priority="critical")

            def assert_conflict():
                response = client.post(url, json=body)
                assert response.status_code == 409 and response.json()["detail"] == "agent_next_task_changed"
                assert not calls

            assert_conflict()  # A more urgent task appeared.
            assert _task_now(client, urgent)["status"] == _task_now(client, first)["status"] == "open"
            assert client.patch(f"{TASKS}/{urgent}", json={"status": "cancelled"}).status_code == 200
            assert client.patch(f"{TASKS}/{first}", json={"title": "Changed"}).status_code == 200
            assert_conflict()  # The same task no longer has the displayed content.
            assert client.patch(f"{TASKS}/{first}", json={"assignee": ""}).status_code == 200
            assert_conflict()  # No task left.
            assert client.patch(f"{TASKS}/{first}", json={"assignee": assignee}).status_code == 200
            current = client.get(AGENTS).json()["agents"][0]["next_task"]
            assert current == {"id": first, "title": "Changed", "version": _task_now(client, first)["version"]}
            body["expected_task_version"] = current["version"]
            started = client.post(url, json=body)
            assert started.status_code == 200 and started.json()["execution"]["task_id"] == first
            receipt = _finished(client, owner, agent, started)["execution"]
            assert receipt["state"] == "completed"
            # Retrying the same request replays the receipt, even with a new queue head.
            other = _task(client, owner, "Next", assignee)
            assert client.post(url, json=body).json()["execution"] == receipt
            reused = client.post(url, json={**body, "expected_task_id": other, "expected_task_version": 1})
            assert reused.status_code == 409 and reused.json()["detail"] == "agent_next_task_changed"
            assert len(calls) == 1


def test_partial_or_malformed_manual_task_guards_never_start_a_run(workspace):
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            task = _task(client, owner, "First", f"system-blueprint-{agent}")
            args = {"expected_version": 1, "configuration_version": client.get(AGENTS).json()["configuration_version"],
                    "start_request_id": "s" * 32, "expected_task_id": task, "expected_task_version": 1}
            for field in ("expected_task_id", "expected_task_version"):
                for bad in (None, True, 0, -1, 1.0, "1", [], 2**64, "absent"):
                    payload = dict(args, **{field: bad})
                    if bad == "absent":
                        del payload[field]
                    result = client.post(f"{BLUEPRINTS}/{agent}/start", json=payload)
                    assert result.status_code == 422 and result.json()["detail"] == "invalid_expected_task"
            assert _task_now(client, task)["status"] == "open"
            assert calls == []

def test_running_host_rechecks_role_source_without_erasing_the_agent(workspace):
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner)
        before, = client.get(AGENTS).json()["agents"]
        assert before["enabled"]
        task = _task(client, owner, "Keep this task", before["id"])
        repo = workspace / "modules" / MODULE
        moved = workspace / "removed"
        repo.rename(moved)
        unavailable, = client.get(AGENTS).json()["agents"]
        assert not unavailable["enabled"]
        assert unavailable["runtime_reason_code"] == "agent_role_source_removed"
        assert _start(client, owner, agent).status_code == 409
        assert _task_now(client, task)["status"] == "open" and not calls
        assert not client.get("/api/agenten/library").json().get("templates")
        moved.rename(repo)
        assert client.get(AGENTS).json()["agents"][0]["enabled"]
        assert _finished(client, owner, agent, _start(client, owner, agent))["execution"]["terminal"]
        assert len(calls) == 1 and _task_now(client, task)["status"] == "review"

def test_changed_role_pin_stops_chats_workers_and_preserves_a_handwritten_role(workspace):
    from test_gui_chat import CHAT, READY

    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner)
        own = _payload(name="personal", title="Personal", persona_role="task_worker", module_role_origin=None)
        personal = client.post(BLUEPRINTS, json=own).json()["id"]
        assert _setup(client, owner, personal).status_code == 200
        repo = workspace / "modules" / MODULE
        _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "--allow-empty", "-qm", "A different source revision")
        agents = {row["blueprint_id"]: row for row in client.get(AGENTS).json()["agents"]}
        assert agents[personal]["enabled"] and not agents[agent]["enabled"]
        assert agents[agent]["runtime_reason_code"] == "agent_role_source_changed"
        chat_id = f"slot:module-role-{agent}-v1:" + "e" * 32
        assert "agent_role_source_changed" in client.get(READY, params={"chat_id": chat_id}).text
        rejected = client.post(CHAT, json={"chat_id": chat_id, "prompt": "Do not send"})
        assert rejected.status_code == 409 and rejected.json()["detail"] == "agent_role_source_changed"
        assert not calls
        assert client.get(f"{BLUEPRINTS}/{agent}").json()["version"] == 1


def test_removing_role_after_claim_prevents_inference(workspace, monkeypatch):
    launch = AgentRuns._launch

    def remove_source(self, *args):
        (workspace / "modules" / MODULE).rename(workspace / "removed")
        return launch(self, *args)

    monkeypatch.setattr(AgentRuns, "_launch", remove_source)
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner)
        task = _task(client, owner, "Waiting", f"system-blueprint-{agent}")
        run = _finished(client, owner, agent, _start(client, owner, agent))["execution"]
        assert run["state"] == "blocked" and run["error_code"] == "agent_role_source_removed"
        assert not calls and _task_now(client, task)["status"] == "blocked"


@pytest.mark.parametrize("exit_mode", ["finish", "stop", "restart"])
def test_a_reassigned_running_task_stays_unavailable_for_leases_until_settled(workspace, exit_mode):
    with model_server() as (config, calls, release):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            task = _task(client, owner, "HANG", "review-documentation")
            url = f"{TASKS}/{task}"
            started = _start(client, owner, agent)
            _model_busy(calls, 1)
            generation = started.json()["execution"]["generation"]
            run_url = f"{BLUEPRINTS}/{agent}/runs/{generation}"
            moved = client.patch(url, json={"assignee": "Operator", "assignee_kind": "text"}).json()["task"]
            body = {"expected_fence": 0, "expected_version": moved["version"]}
            assert client.post(url + "/lease", json=body).status_code == 409
            seen = client.get(TASKS).json()["tasks"][0]
            assert moved["lease"] == seen["lease"] == _task_now(client, task)["lease"]
            assert moved["lease"]["state"] == "ineligible"
            if exit_mode == "stop":
                assert client.post(run_url + "/stop").json()["execution"]["terminal"] is True
            if exit_mode == "finish":
                release.set()
                assert _finished(client, owner, agent, started)["execution"]["terminal"] is True

        with local_client(_app(workspace, config)) as restarted:
            restarted.headers.update(owner)
            state = restarted.get(run_url).json()["execution"]
            assert state["terminal"] is True
            if exit_mode != "finish":
                assert state["state"] == "interrupted"
            current = _task_now(restarted, task)
            assert current["lease"]["state"] == "free"
            assert current["assignee"] == "Operator"
            assert moved["status"] == "in_progress"
            for key in ("version", "status", "metadata", "description", "updated_at"):
                assert current[key] == moved[key]
            body["expected_version"] = current["version"]
            claim = restarted.post(url + "/lease", json=body).json()
            assert claim["fence"] == 1
            release.set()
            assert _task_now(restarted, task)["lease"]["state"] == "active"


def test_an_explicit_handoff_to_an_agent_finishes_the_lease(workspace):
    with model_server() as (config, _, _), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, owner)
        task = _task(client, owner, "Review", "")
        url = f"{TASKS}/{task}"
        hold = client.post(url + "/lease", json={"expected_fence": 0, "expected_version": 1}).json()
        proof = {"lease_id": hold["lease_id"], "fence": hold["fence"]}
        handoff = {"assignee": f"system-blueprint-{agent}", "assignee_kind": "agent", "expected_version": 1}
        assert client.patch(url, json=handoff).status_code == 409
        moved = client.patch(url, json={**handoff, "lease": proof}).json()["task"]
        assert moved["lease"]["state"] == "ineligible"
        assert client.post(url + "/lease/renew", json=proof).status_code == 409
        assert _finished(client, owner, agent, _start(client, owner, agent))["execution"]["terminal"] is True
        assert _task_now(client, task)["status"] == "review"
