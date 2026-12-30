"""An explicit shared task from a private chat, bound to exactly one stored turn."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_agent_retries import _attempt, _later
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
    device_headers,
    local_client,
    model_server,
)
from test_agent_runs import workspace as workspace
from test_gui_chat import CHAT, CHAT_ID, OTHER_ID
from test_task_worker import _agent as _worker_agent
from test_task_worker import _wait_for, worker_host  # noqa: F401

from mile201.agent_runs import RETRY_DELAYS
from mile201.db import SCHEMA_VERSION, DatabaseSchemaError, Mile201DB

HANDOFF = "/api/chat-control/handoffs"
HISTORY = "/api/chat-control/history"
CAPS = "/api/gui/capabilities"


def _turn(client, headers, agent, chat=CHAT_ID):
    reply = client.post(CHAT, headers=headers, json={"chat_id": chat, "prompt": "Private conversation only"})
    assert reply.status_code == 200 and reply.headers["X-Mile201-Chat-Sequence"] == "1"
    config = client.get(AGENTS, headers=headers).json()["configuration_version"]
    return {"chat_id": chat, "sequence": 1, "blueprint_id": agent, "blueprint_version": 1,
            "configuration_version": config, "title": "Check the document", "description": "Use the outline.",
            "confirm_shared_task": True}


def _history(client, headers, chat=CHAT_ID):
    return client.get(HISTORY, headers=headers, params={"chat_id": chat})


def _done(client, headers, receipt):
    for _ in range(160):
        row = _history(client, headers).json()["turns"][0]["handoff"]
        assert row["run"] == receipt["run"]
        if row["state"] != "running":
            return row
        time.sleep(0.05)
    raise AssertionError("handoff did not finish")


def test_only_the_approved_text_goes_to_the_selected_agent_and_survives_restart(workspace):
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner, peer = device_headers(client), device_headers(client)
            capabilities = client.get(CAPS, headers=owner).json()
            assert any(r["path"] == HANDOFF and r["method"] == "POST" and r["available"]
                       and r["auth"] == "device-bearer" for r in capabilities["endpoints"])
            first = _agent(client, owner)
            agent = _agent(client, owner, name="second-reviewer", title="Second reviewer")
            older = _task(client, owner, "Earlier", f"system-blueprint-{agent}", priority="critical")
            payload = _turn(client, owner, agent)
            post = client.post(HANDOFF, headers=owner, json=payload)
            assert post.status_code == 200
            answer = post.json()
            assert answer["ok"] and answer["chat_id"] == CHAT_ID and answer["sequence"] == 1
            r = answer["handoff"]
            assert r["agent_id"] == f"system-blueprint-{agent}" and r["task_id"] != older
            final = _done(client, owner, r)
            assert final["state"] == "completed" and final["reason_code"] is None
            url = f"{BLUEPRINTS}/{agent}/runs/{r['run']}"
            result = client.get(url, headers=owner).json()
            assert result["execution"]["task_id"] == r["task_id"]
            assert result["result"].startswith("Antwort auf: Check the document")
            assert client.get(url, headers=peer).status_code == 404
            assert client.get(f"{BLUEPRINTS}/{first}/runs/{r['run']}", headers=owner).status_code == 404
            assert _history(client, peer).status_code == 404
            shared = client.get(TASKS, headers=peer).json()["tasks"]
            assert len(shared) == 2 and next(t for t in shared if t["id"] == older)["status"] == "open"
            task = next(t for t in shared if t["id"] == r["task_id"])
            assert task["title"] == payload["title"] and task["status"] == "review"
            assert task["assignee_kind"] == "agent" and task["assignee"] == r["agent_id"]
            assert task["priority"] == "high"
            assert len(calls) == 2 and calls[1]["messages"][-1]["content"] == "Check the document\n\nUse the outline."
            for private in ["Private conversation only", CHAT_ID, "device:"]:
                assert private not in json.dumps([shared, calls[1]])
            assert "result" not in final and "answer" not in final
            assert client.post(HANDOFF, headers=owner, json={**payload, "title": "Different"}).status_code == 409
            assert client.post(HANDOFF, headers=owner, json={**payload, "blueprint_id": first}).status_code == 409
        with local_client(_app(workspace, config)) as client:
            assert _history(client, owner).json()["turns"][0]["handoff"] == final
            assert client.post(HANDOFF, headers=owner, json=payload).json()["handoff"] == final
            assert client.get(url, headers=owner).json()["result"] == result["result"]
            assert len(calls) == 2 and len(client.get(TASKS, headers=owner).json()["tasks"]) == 2


def test_repeated_confirmation_and_racing_tabs_start_one_run(workspace):
    with model_server() as (config, calls, release), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        agent = _agent(client, owner)
        payload = {**_turn(client, owner, agent), "title": "HANG approved text"}
        try:
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(lambda _: client.post(HANDOFF, json=payload, headers=owner), range(6)))
            assert all(reply.status_code == 200 for reply in results)
            receipts = [reply.json()["handoff"] for reply in results]
            assert len({(r["task_id"], r["run"]) for r in receipts}) == 1
            _model_busy(calls, 2)
            assert len(calls) == 2
            assert client.get(TASKS, headers=owner).json()["total"] == 1
        finally:
            release.set()
        assert _done(client, owner, receipts[0])["state"] == "completed"


def test_reject_stale_unconfirmed_missing_and_other_devices_before_writing(workspace):
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        owner, peer = device_headers(client), device_headers(client)
        agent = _agent(client, owner)
        other = _agent(client, peer, name="another")
        payload = _turn(client, owner, agent)
        assert client.post(HANDOFF, json=payload).status_code == 401
        assert client.post(HANDOFF, headers=peer, json=payload).status_code == 404
        for changes, status in [
            ({"title": "   "}, 422), ({"title": "x" * 501}, 422), ({"sequence": True}, 422),
            ({"confirm_shared_task": False}, 422), ({"confirm_shared_task": 1}, 422), ({"sequence": 2}, 404),
            ({"blueprint_id": other}, 404), ({"chat_id": OTHER_ID}, 404), ({"chat_id": "agent:3"}, 422),
            ({"metadata": {"source": CHAT_ID}}, 422), ({"configuration_version": "0" * 64}, 409),
            ({"blueprint_version": 99}, 409),
        ]:
            reply = client.post(HANDOFF, headers=owner, json={**payload, **changes})
            assert reply.status_code == status, (changes, reply.text[:120])
        assert client.get(TASKS, headers=owner).json()["tasks"] == []
        assert "handoff" not in _history(client, owner).json()["turns"][0]
        assert len(calls) == 1


def test_a_busy_slot_rolls_back_the_task_and_the_conversation_link(workspace):
    with model_server() as (config, calls, release), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        agent = _agent(client, owner)
        payload = _turn(client, owner, agent)
        _task(client, owner, "HANG earlier", f"system-blueprint-{agent}")
        run = _start(client, owner, agent)
        try:
            _model_busy(calls, 2)
            assert client.post(HANDOFF, headers=owner, json=payload).status_code == 409
            assert client.get(TASKS, headers=owner).json()["total"] == 1
            assert "handoff" not in _history(client, owner).json()["turns"][0]
        finally:
            release.set()
        _finished(client, owner, agent, run)
        made = client.post(HANDOFF, headers=owner, json=payload)
        assert _done(client, owner, made.json()["handoff"])["state"] == "completed"
        assert len(calls) == 3


def test_upgrade_keeps_existing_turns_and_never_resets_a_missing_handoff_ledger(tmp_path):
    db = Mile201DB(workspace=tmp_path)
    db.init()
    assert db.save_gui_chat_turn(CHAT_ID, 1, "binding", "original", "answer")
    before = db.create_task(title="Prior work")
    with db._connect() as conn:
        conn.execute("ALTER TABLE device_agent_appointments DROP COLUMN start_cause_json")
        conn.execute("ALTER TABLE device_agent_runs DROP COLUMN start_cause_json")
        conn.execute("DROP TABLE IF EXISTS gui_chat_handoffs")
        conn.execute("DELETE FROM schema_migrations WHERE version > 14")
        conn.execute("PRAGMA user_version=14")
    for _ in range(2):
        assert db.init()["schema_version"] == SCHEMA_VERSION >= 15
        assert db.get_task(before["id"]) == before
        assert db.read_gui_chat_turns(CHAT_ID, limit=1)[0]["prompt"] == "original"
        assert "gui_chat_handoffs" in db.health_check()["tables"]
    with db._connect() as conn:
        conn.execute("ALTER TABLE gui_chat_handoffs RENAME TO inaccessible_handoffs")
    with pytest.raises(DatabaseSchemaError):
        db.init()
    assert db.health_check()["missing_tables"] == ["gui_chat_handoffs"]

def test_a_revoked_device_cannot_commit_a_handoff_after_initial_authorization(workspace, monkeypatch):
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        owner, peer = device_headers(client), device_headers(client)
        agent = _agent(client, owner)
        payload = _turn(client, owner, agent)
        runner = client.app.state.blueprints.runner
        original = runner.start_chat_task

        def revoke(*args, **kwargs):
            assert client.post("/api/device-auth/logout", headers=owner).status_code == 204
            return original(*args, **kwargs)

        monkeypatch.setattr(runner, "start_chat_task", revoke)
        assert client.post(HANDOFF, headers=owner, json=payload).status_code in (401, 404)
        assert len(calls) == 1
        assert client.get(TASKS, headers=peer).json()["tasks"] == []


def test_a_failed_worker_launch_reports_blocked_and_cannot_replay(workspace, monkeypatch):
    import threading

    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        owner = device_headers(client)
        agent = _agent(client, owner)
        payload = _turn(client, owner, agent)
        start = threading.Thread.start

        def launch(thread):
            if getattr(thread._target, "__name__", "") == "_execute":
                raise RuntimeError("thread unavailable")
            return start(thread)

        monkeypatch.setattr(threading.Thread, "start", launch)
        first = client.post(HANDOFF, headers=owner, json=payload).json()["handoff"]
        assert first["state"] == "blocked" and first["reason_code"] == "agent_run_not_started"
        monkeypatch.setattr(threading.Thread, "start", start)
        assert client.post(HANDOFF, headers=owner, json=payload).json()["handoff"] == first
        assert len(calls) == 1
        assert client.get(TASKS, headers=owner).json()["total"] == 1

def test_two_agents_with_the_same_title_only_use_the_explicit_specialist(tmp_path):
    from test_agent_profiles import _setup
    from test_installed_skill_roles import PROMPT as SKILL_TEXT
    from test_installed_skill_roles import _prepare, _write
    from test_role_composition import choices, payload
    from test_roles import PROMPT

    from mile201.app import create_app

    _write(tmp_path, _prepare(tmp_path))
    with model_server() as (config, calls, _), local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
        owner = device_headers(c)
        both = choices(c, owner)
        keys = []
        for name in ("left-role", "right-role"):
            profile = payload(both, name=name, title="Elif")
            key = c.post(BLUEPRINTS, headers=owner, json=profile).json()["id"]
            assert _setup(c, owner, key).status_code == 200
            keys.append(key)
        first, selected = keys
        assert first != selected
        assert [row["name"] for row in c.get(AGENTS, headers=owner).json()["agents"]] == ["Elif", "Elif"]
        body = _turn(c, owner, selected)
        body["title"] = "@" + both[1]["id"] + " Check the outline"
        posted = c.post(HANDOFF, headers=owner, json=body)
        assert posted.status_code == 200
        final = _done(c, owner, posted.json()["handoff"])
        assert final["agent_id"] == f"system-blueprint-{selected}" and final["state"] == "completed"
        assert c.get(f"{BLUEPRINTS}/{first}/runs/{final['run']}", headers=owner).status_code == 404
        report = c.get(f"{BLUEPRINTS}/{selected}/runs/{final['run']}", headers=owner).json()
        role = report["role_assignment"]
        assert role["source_ref"] == both[1]["id"] and role["source_revision"] == both[1]["source_revision"]
        assert role["reason"] == "explicit"
        assert len(calls) == 2 and PROMPT in calls[-1]["messages"][0]["content"]
        assert SKILL_TEXT.strip() not in str(calls[-1]) and "Private conversation only" not in str(calls[-1])
        assert "tools" not in calls[-1]


def test_an_unpaired_host_has_neither_handoff_nor_receipt_header(tmp_path):
    from mile201.app import create_app

    token = "t" * 40
    with model_server() as (config, calls, _), local_client(create_app(
            workspace=tmp_path, gui_chat_config=config, auth_token=token, device_auth=False)) as client:
        auth = {"Authorization": f"Bearer {token}"}
        endpoints = client.get(CAPS, headers=auth).json()["endpoints"]
        assert all(row["path"] != HANDOFF for row in endpoints)
        assert HANDOFF not in client.app.openapi()["paths"]
        # The generic GET for static pages matches the URL, but no POST route exists here.
        assert client.post(HANDOFF, headers=auth, json={}).status_code == 405
        response = client.post(CHAT, headers=auth, json={"chat_id": CHAT_ID, "prompt": "Just a question"})
        assert response.status_code == 200 and "X-Mile201-Chat-Sequence" not in response.headers
        assert len(calls) == 1

def test_chat_receipt_follows_a_recovered_attempt_without_replacing_the_first(worker_host):  # noqa: F811
    app, calls, release = worker_host
    with local_client(app()) as c:
        owner = device_headers(c)
        c.headers.update(owner)
        key = _worker_agent(c, auto_work=True)
        body = {**_turn(c, owner, key), "title": "Wait", "description": ""}
        original = c.post(HANDOFF, json=body).json()["handoff"]
        _wait_for(lambda: len(calls) == 2)
        assert original["state"] == "running"
    with local_client(app()) as c:
        c.headers.update(owner)
        task = original["task_id"]
        url = f"{BLUEPRINTS}/{key}/runs/"
        first = original["run"]
        failed = _history(c, owner).json()["turns"][0]["handoff"]
        assert failed["run"] == first and failed["reason_code"] == "agent_run_interrupted"
        assert failed["retry_pending"] and "follow_up" not in failed
        assert c.get(url + first).json()["retry_pending"]
        release.set()
        _later(c, RETRY_DELAYS[0] + 1)
        assert _attempt(c, task, count=2)["status"] == "review"
        linked = _history(c, owner).json()["turns"][0]["handoff"]
        assert linked["run"] == first and linked["state"] == "interrupted" and not linked.get("retry_pending")
        final = linked["follow_up"]
        assert final["state"] == "completed" and final["task_id"] == task and final["agent_id"] == original["agent_id"]
        assert final["run"] != first and c.get(url + first).json()["follow_up"] == final
        answer = c.get(url + final["run"]).json()
        assert answer["handoff_origin"] == first and answer["result"] == "Result for Wait"
        assert c.post(HANDOFF, json=body).json()["handoff"] == linked
        assert len(calls) == 3
    with local_client(app()) as c:
        assert _history(c, owner).json()["turns"][0]["handoff"] == linked
        assert c.get(url + final["run"], headers=device_headers(c)).status_code == 404


@pytest.mark.parametrize("change", ["none", "task", "profile", "manual"])
def test_only_unchanged_automatic_retries_belong_to_the_chat(worker_host, monkeypatch, change):  # noqa: F811
    from types import SimpleNamespace

    from mile201 import agent_runs

    app, _, _ = worker_host
    outcomes = ["backend_error", "backend_error", "ok"]

    async def ask(_module, _provider, _persona, prompt, _generation):
        status = outcomes.pop(0)
        return SimpleNamespace(ok=status == "ok", status=status, answer=f"Result for {prompt}")

    monkeypatch.setattr(agent_runs, "ask_model", ask)
    with local_client(app()) as c:
        owner = device_headers(c)
        c.headers.update(owner)
        key = _worker_agent(c, auto_work=True)
        body = _turn(c, owner, key)
        first = c.post(HANDOFF, json=body).json()["handoff"]
        task = first["task_id"]
        failed = _done(c, owner, first)
        assert failed["retry_pending"] and failed["reason_code"] == "agent_run_model_failed"
        if change == "task":
            current = c.get(f"{TASKS}/{task}").json()["task"]
            patch = {"title": "A later task", "expected_version": current["version"]}
            assert c.patch(f"{TASKS}/{task}", json=patch).status_code == 200
        elif change == "profile":
            from test_agent_profiles import _setup

            assert _setup(c, owner, key, auto_work=True).status_code == 200
        if change == "manual":
            payload = {"expected_version": 1, "configuration_version": body["configuration_version"],
                       "start_request_id": "c" * 32}
            assert c.post(f"{BLUEPRINTS}/{key}/start", json=payload).status_code == 200
            _wait_for(lambda: not c.get(AGENTS).json()["agents"][0]["running"])
        else:
            _later(c, RETRY_DELAYS[0] + 1)
            assert _attempt(c, task, count=2)["status"] == "open"
        retry = _history(c, owner).json()["turns"][0]["handoff"]
        if change == "none":
            assert retry["retry_pending"] and retry["follow_up"]["state"] == "blocked"
        else:
            assert "follow_up" not in retry and not retry.get("retry_pending")
        _later(c, RETRY_DELAYS[1] + 1)
        assert _attempt(c, task, count=3)["status"] == "review"
        end = _history(c, owner).json()["turns"][0]["handoff"]
        assert end["run"] == first["run"] and not end.get("retry_pending")
        if change == "none":
            assert end["follow_up"]["state"] == "completed" and end["follow_up"]["run"] != retry["follow_up"]["run"]
        else:
            assert "follow_up" not in end
