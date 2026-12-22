import json
import threading
from types import SimpleNamespace

import pytest
from test_agent_profiles import AGENTS, CONFIG, _grants, _setup
from test_agent_runs import _agent, _app, _finished, _start, _task, model_server, workspace  # noqa: F401
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS
from test_upgrade import _legacy_agent

from mile201 import agent_runs
from mile201.adapters import AdapterRegistry
from mile201.agent_memory import AgentMemory
from mile201.app import create_app

chat = pytest.importorskip("miles201_chat")
usmc = pytest.importorskip("usmc")
with_context = pytest.mark.skipif(not hasattr(usmc.USMCClient, "read_agent_context"), reason="needs scoped USMC context")


def _url(agent):
    return f"/api/agents/system-blueprint-{agent}/memory"


def test_an_agent_reads_only_its_own_notes_at_every_run(workspace):  # noqa: F811
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        headers = device_headers(client)
        agent = _agent(client, headers)
        other = _agent(client, headers, name="other", title="Other")
        for target in (agent, other):
            assert _grants(client, headers, target, memory_mode="private").status_code == 200
        assert client.get(_url(agent), headers=headers).json()["entries"] == []
        assert not list(workspace.rglob("*.memory.db"))  # Reading creates no file.

        assert client.post(_url(agent), headers=headers, json={"content": " Antworte in Stichpunkten. "}).status_code == 201
        assert client.post(_url(other), headers=headers, json={"content": "Nur für den anderen."}).status_code == 201
        saved = client.get(_url(agent), headers=headers).json()["entries"]
        assert [entry["content"] for entry in saved] == ["Antworte in Stichpunkten."]

        _task(client, headers, "Zusammenfassen", f"system-blueprint-{agent}")
        run = _finished(client, headers, agent, _start(client, headers, agent))
        assert run["execution"]["state"] == "completed"
        system = calls[-1]["messages"][0]["content"]
        assert "- Antworte in Stichpunkten." in system and "Nur für den anderen." not in system

        # The entry ID of another agent deletes nothing.
        assert client.delete(f"{_url(other)}/{saved[0]['id']}", headers=headers).status_code == 404
        assert client.delete(f"{_url(agent)}/{saved[0]['id']}", headers=headers).json()["entries"] == []


def test_notes_are_private_bounded_and_go_with_the_role(workspace):  # noqa: F811
    with model_server() as (config, _, _), local_client(_app(workspace, config)) as client:
        headers = device_headers(client)
        agent = _agent(client, headers)
        assert _grants(client, headers, agent, memory_mode="private").status_code == 200
        assert client.get(_url(agent)).status_code == 401
        stranger = device_headers(client)
        for response in (client.get(_url(agent), headers=stranger),
                         client.post(_url(agent), headers=stranger, json={"content": "fremd"}),
                         client.delete(f"{_url(agent)}/1", headers=stranger)):
            assert response.status_code == 404
        for content in ("", "  ", None, 5, "a\0b", "x" * 1_001):
            assert client.post(_url(agent), headers=headers, json={"content": content}).status_code == 422
        for _ in range(8):
            assert client.post(_url(agent), headers=headers, json={"content": "x" * 1_000}).status_code == 201
        full = client.post(_url(agent), headers=headers, json={"content": "y"})
        assert (full.status_code, full.json()["detail"]) == (409, "agent_memory_full")

        memory = AgentMemory(client.app.state.db.path, client.app.state.adapters)
        assert len(memory.entries(agent)) == 8
        assert client.delete(f"{BLUEPRINTS}/{agent}?expected_version=1", headers=headers).status_code == 200
        assert memory.entries(agent) == []


def test_without_usmc_agents_still_run_and_the_reason_is_named(workspace, monkeypatch):  # noqa: F811
    with model_server() as (config, _, _), local_client(_app(workspace, config)) as client:
        headers = device_headers(client)
        agent = _agent(client, headers)
        assert _grants(client, headers, agent, memory_mode="private").status_code == 200
    load = AdapterRegistry.get_loaded_module
    monkeypatch.setattr(AdapterRegistry, "get_loaded_module", lambda self, name: None if name == "usmc" else load(self, name))
    with model_server() as (config, _, _), local_client(_app(workspace, config)) as client:
        listing = client.get(AGENTS, headers=headers).json()
        assert listing["memory_modes"] == ["none"]
        assert listing["memory_unavailable_reason"] == "agent_memory_module_unavailable"
        missing = client.get(_url(agent), headers=headers)
        assert (missing.status_code, missing.json()["detail"]) == (503, "agent_memory_module_unavailable")
        _task(client, headers, "Zusammenfassen", f"system-blueprint-{agent}")
        run = _finished(client, headers, agent, _start(client, headers, agent))
        assert run["execution"]["state"] == "completed"
        assert _grants(client, headers, agent, memory_mode="none").json()["memory_mode"] == "none"
        assert client.delete(f"{BLUEPRINTS}/{agent}?expected_version=1", headers=headers).status_code == 200


@pytest.mark.parametrize("profile", (None, "marker"))
def test_both_catalogs_offer_the_memory(tmp_path, profile):
    memory = AgentMemory(tmp_path / "mile201.db", AdapterRegistry(profile=profile))
    memory.add(1, "Antworte kurz.")
    assert memory.reason is None and [entry["content"] for entry in memory.entries(1)] == ["Antworte kurz."]


def test_a_run_names_unreadable_notes_as_its_reason(workspace):  # noqa: F811
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        headers = device_headers(client)
        agent = _agent(client, headers)
        assert _grants(client, headers, agent, memory_mode="private").status_code == 200
        AgentMemory(client.app.state.db.path, client.app.state.adapters).path.write_bytes(b"not a database" * 100)
        _task(client, headers, "Zusammenfassen", f"system-blueprint-{agent}")
        run = _finished(client, headers, agent, _start(client, headers, agent))
        assert run["execution"]["error_code"] == "agent_run_memory_unavailable" and calls == []


def _isolated_app(tmp_path, monkeypatch):
    # Exercise the actual module interfaces without depending on installed distribution metadata.
    registry = AdapterRegistry(specs=())
    modules = {"usmc": usmc, "201miles-chat": chat}
    monkeypatch.setattr(registry, "get_loaded_module", modules.get)
    return create_app(workspace=tmp_path, gui_chat_config=CONFIG, adapters=registry)


def test_schema_6_notes_survive_upgrade_but_require_an_explicit_grant(tmp_path, monkeypatch):
    async def echo(_module, _provider, persona, _prompt, _generation):
        return SimpleNamespace(ok=True, answer=persona)

    monkeypatch.setattr(agent_runs, "ask_model", echo)
    path = tmp_path / "state" / "mile201.db"
    path.parent.mkdir()
    owner = _legacy_agent(path, 6)
    registry = AdapterRegistry(specs=())
    monkeypatch.setattr(registry, "get_loaded_module", {"usmc": usmc}.get)
    AgentMemory(path, registry).add(7, "LEGACY_PRIVATE")
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        assert client.get(AGENTS, headers=owner).json()["agents"][0]["memory_mode"] == "none"
        assert client.get(_url(7), headers=owner).status_code == 403
        _task(client, owner, "Vorher", "system-blueprint-7")
        before = _finished(client, owner, 7, _start(client, owner, 7, "before-upgrade-grant"))
        assert before["execution"]["state"] == "completed" and "LEGACY_PRIVATE" not in before["result"]
        assert _grants(client, owner, 7, memory_mode="private").json()["memory_mode"] == "private"
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        saved = client.get(_url(7), headers=owner).json()["entries"]
        assert [entry["content"] for entry in saved] == ["LEGACY_PRIVATE"]
        assert client.get(_url(7), headers=device_headers(client)).status_code == 404
        _task(client, owner, "Nachher", "system-blueprint-7")
        after = _finished(client, owner, 7, _start(client, owner, 7, "after-upgrade-grant"))
        assert after["execution"]["state"] == "completed" and "LEGACY_PRIVATE" in after["result"]


def _own(client, headers, name, mode):
    saved = client.post(BLUEPRINTS, headers=headers, json={
        "kind": "role", "name": name, "title": name, "persona_prompt": "Role", "persona_role": "task_worker",
        "expected_version": 0, "governance": {"memory_mode": "both"},
    }).json()
    result = _setup(client, headers, saved["id"], permissions={"memory_mode": mode})
    assert result.status_code == 200 and result.json()["memory_mode"] == mode
    return saved["id"]


@with_context
def test_context_modes_and_echoed_answers_are_isolated_by_owner_and_agent(tmp_path, monkeypatch):
    prompts = []

    async def echo(_module, _provider, persona, prompt, _generation):
        prompts.append((persona, prompt))
        return SimpleNamespace(ok=True, answer=persona)

    monkeypatch.setattr(agent_runs, "ask_model", echo)
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        owner, peer = device_headers(client), device_headers(client)
        a = _own(client, owner, "alpha", "both")
        b = _own(client, owner, "beta", "both")
        c = _own(client, peer, "gamma", "shared")
        assert client.get(AGENTS, headers=owner).json()["memory_modes"] == ["none", "private", "shared", "both"]
        group = "?scope=shared"
        assert client.post(_url(a), headers=owner, json={"content": "SECRET_A"}).status_code == 201
        assert client.post(_url(b), headers=owner, json={"content": "SECRET_B"}).status_code == 201
        assert client.post(_url(a) + "?scope=private&scope=shared", headers=owner, json={"content": "x"}).status_code == 422
        first = client.post(_url(a) + group, headers=owner, json={"content": "TEAM_1"}).json()
        assert first["scope"] == "shared" and first["memory_mode"] == "both"
        assert client.get(_url(b) + group, headers=owner).json()["entries"] == first["entries"]
        assert client.get(_url(c) + group, headers=peer).json()["entries"] == []
        assert client.post(_url(c) + group, headers=peer, json={"content": "TEAM_2"}).status_code == 201
        entry = first["entries"][0]["id"]
        assert client.delete(f"{_url(c)}/{entry}{group}", headers=peer).status_code == 404
        assert client.delete(f"{_url(a)}/{entry}", headers=owner).status_code == 404
        assert client.get(_url(a) + group, headers=peer).status_code == 404
        assert client.post(_url(a), headers=owner, json={"content": "x", "agent_id": "default"}).status_code == 422
        memory = client.app.state.blueprints.runner.memory
        usmc.USMCClient(db_path=memory.path, agent_id="default").add_working("GLOBAL")
        for mode, own, shared in (("private", True, False), ("shared", False, True),
                                  ("both", True, True), ("none", False, False)):
            assert _grants(client, owner, a, memory_mode=mode).json()["memory_mode"] == mode
            for scope, permitted in (("private", own), ("shared", shared)):
                path = _url(a) + "?scope=" + scope
                assert client.get(path, headers=owner).status_code == (200 if permitted else 403)
                if not permitted:
                    assert client.post(path, headers=owner, json={"content": "x"}).status_code == 403
                    assert client.delete(f"{_url(a)}/{entry}?scope={scope}", headers=owner).status_code == 403
            task = _task(client, owner, "Job", f"system-blueprint-{a}",
                         metadata={"memory_mode": "both", "include_tasks": True, "agent_id": "default"})
            with monkeypatch.context() as patch:
                if mode == "none":
                    patch.setattr(memory, "prompt", lambda *_a, **_kw: pytest.fail("No memory access permitted"))
                run = _finished(client, owner, a, _start(client, owner, a, "request-" + mode))
            assert run["execution"]["state"] == "completed"
            system, prompt = prompts[-1]
            assert prompt == "Job" and run["result"] == system
            assert ("SECRET_A" in system) == own and ("TEAM_1" in system) == shared
            assert all(value not in system for value in ("SECRET_B", "TEAM_2", "GLOBAL"))
            if mode == "both":
                assert system.index("Eigene Merksätze") < system.index("SECRET_A") < system.index("Gemeinsame Merksätze")
            board = client.get(f"/api/tasks/{task}", headers=peer).json()["task"]
            note = board["metadata"]["agent_run"]
            assert bool(note.get("result_private")) == (own or shared)
            if own or shared:
                assert note["worker_id"] == f"system-blueprint-{a}" and "result_available" not in note
                own_task = client.get(f"/api/tasks/{task}", headers=owner).json()["task"]
                assert own_task["metadata"]["agent_run"]["result_available"] is True
                assert all("result_available" not in json.dumps(item) for item in client.get("/api/tasks", headers=peer).json()["tasks"])
                fake = _task(client, peer, "Fake", "", metadata={"agent_run": {**note, "result_available": True}})
                assert "result_available" not in client.get(f"/api/tasks/{fake}", headers=owner).text
                assert all(value not in json.dumps(board) for value in ("SECRET_A", "TEAM_1"))
                assert client.get(f"{BLUEPRINTS}/{a}/runs/{note['run']}", headers=peer).status_code == 404
        assert client.delete(f"{BLUEPRINTS}/{a}?expected_version=1", headers=owner).status_code == 200
        assert client.get(_url(b) + group, headers=owner).json()["entries"] == first["entries"]


@with_context
def test_worker_uses_current_grant_and_denies_changes_while_running(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    async def wait(_module, _provider, persona, _prompt, _generation):
        entered.set()
        release.wait(5)
        return SimpleNamespace(ok=True, answer=persona)

    monkeypatch.setattr(agent_runs, "ask_model", wait)
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        owner = device_headers(client)
        agent = _own(client, owner, "worker", "both")
        assert client.post(_url(agent), headers=owner, json={"content": "PRIVATE"}).status_code == 201
        assert client.post(_url(agent) + "?scope=shared", headers=owner, json={"content": "TEAM"}).status_code == 201
        assert _setup(client, owner, agent, auto_work=True).json()["memory_mode"] == "both"
        assert _grants(client, owner, agent, memory_mode="shared").status_code == 200
        _task(client, owner, "Work", f"system-blueprint-{agent}")
        runs = client.app.state.blueprints.runner
        runs.work_once(threading.Event())
        try:
            assert entered.wait(2)
            assert _grants(client, owner, agent, memory_mode="private").status_code == 409
            assert _grants(client, owner, agent, allow_task_context=True).status_code == 409
            assert _setup(client, owner, agent, permissions={"memory_mode": "none"}).status_code == 409
            last = client.get(AGENTS, headers=owner).json()["agents"][0]["last_run"]
        finally:
            release.set()
        result = _finished(client, owner, agent, SimpleNamespace(json=lambda: {"execution": last}))
        assert "TEAM" in result["result"] and "PRIVATE" not in result["result"]


def test_private_only_usmc_cannot_serve_shared_context_or_upgrade_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(usmc.USMCClient, "read_agent_context", None, raising=False)
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        owner = device_headers(client)
        a = _own(client, owner, "legacy", "private")
        assert client.post(_url(a), headers=owner, json={"content": "Private"}).status_code == 201
        listing = client.get(AGENTS, headers=owner).json()
        assert listing["memory_modes"] == ["none", "private"]
        assert listing["memory_unavailable_reason"] == "agent_memory_context_unavailable"
        for mode in ("shared", "both"):
            denied = _grants(client, owner, a, memory_mode=mode)
            assert denied.status_code == 503 and denied.json()["detail"] == "agent_memory_context_unavailable"
        assert client.get(AGENTS, headers=owner).json()["configuration_version"] == listing["configuration_version"]
        assert _grants(client, owner, a, memory_mode="none").status_code == 200
        assert _setup(client, owner, a).json()["memory_mode"] == "none"


@with_context
def test_context_keeps_all_active_notes_and_rejects_mismatched_results(tmp_path, monkeypatch):
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        owner = device_headers(client)
        agent = _own(client, owner, "reader", "both")
        memory = client.app.state.blueprints.runner.memory
        for index in range(7):
            memory.add(agent, f"Note {index}")
        private = f"system-blueprint-{agent}"
        assert memory.prompt(agent, device="fixture", mode="private").count("- Note ") == 7
        original = usmc.USMCClient.read_agent_context

        def wrong_scope(instance, **fields):
            assert fields["verified_agent_id"] == private and fields["verified_shared_id"].startswith("team:")
            assert fields["working_only"] is True and fields["max_items"] is None
            result = original(instance, **fields)
            result["private"]["working"][0]["agent_id"] = "default"
            return result

        monkeypatch.setattr(usmc.USMCClient, "read_agent_context", wrong_scope)
        _task(client, owner, "Job", private)
        run = _finished(client, owner, agent, _start(client, owner, agent))
        assert run["execution"]["error_code"] == "agent_run_memory_unavailable"


@with_context
def test_existing_shared_grant_blocks_on_older_module_but_remains_revocable(tmp_path, monkeypatch):
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        owner = device_headers(client)
        agent = _own(client, owner, "shared-reader", "both")
    monkeypatch.setattr(usmc.USMCClient, "read_agent_context", None)
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        listing = client.get(AGENTS, headers=owner).json()
        assert listing["agents"][0]["runtime_reason_code"] == "agent_memory_context_unavailable"
        assert _start(client, owner, agent).json()["detail"] == "agent_memory_context_unavailable"
        changed = _grants(client, owner, agent, allow_task_context=True).json()
        assert changed["memory_mode"] == "both" and changed["allow_task_context"] is True
        current = client.get(AGENTS, headers=owner).json()["agents"][0]
        assert current["memory_mode"] == "both" and current["allow_task_context"] is True
        assert _grants(client, owner, agent, memory_mode="none").json()["memory_mode"] == "none"


@with_context
def test_receipt_is_readable_only_by_its_owner_after_model_and_memory_are_removed(tmp_path, monkeypatch):
    async def echo(_module, _provider, persona, _prompt, _generation):
        return SimpleNamespace(ok=True, answer=persona)

    monkeypatch.setattr(agent_runs, "ask_model", echo)
    with local_client(_isolated_app(tmp_path, monkeypatch)) as client:
        owner, peer = device_headers(client), device_headers(client)
        agent = _own(client, owner, "archived", "both")
        assert client.post(_url(agent), headers=owner, json={"content": "PROTECTED"}).status_code == 201
        task = _task(client, owner, "Task", f"system-blueprint-{agent}")
        run = _finished(client, owner, agent, _start(client, owner, agent))
        assert run["execution"]["state"] == "completed" and "PROTECTED" in run["result"]

    with local_client(create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))) as client:
        capabilities = client.get("/api/gui/capabilities", headers=owner).json()
        endpoints = {item["path"]: item for item in capabilities["endpoints"]}
        base = BLUEPRINTS + "/{id}"
        assert endpoints[base + "/runs/{run}"]["available"] is True
        assert endpoints[base + "/start"]["available"] is False
        url = f"{BLUEPRINTS}/{agent}/runs/{run['execution']['generation']}"
        assert client.get(url, headers=owner).json() == run
        assert client.get(url, headers=peer).status_code == 404
        assert client.get(url).status_code == 401
        assert client.get(f"/api/tasks/{task}", headers=owner).json()["task"]["metadata"]["agent_run"]["result_available"]
        assert "PROTECTED" not in client.get(f"/api/tasks/{task}", headers=peer).text
        assert _start(client, owner, agent, "new-request").status_code == 409
        changed = _grants(client, owner, agent, allow_task_context=True).json()
        assert changed["memory_mode"] == "both" and changed["allow_task_context"] is True
        current = client.get(AGENTS, headers=owner).json()["agents"][0]
        assert current["memory_mode"] == "both" and current["allow_task_context"] is True
        assert _grants(client, owner, agent, memory_mode="none").json()["allow_task_context"] is True
