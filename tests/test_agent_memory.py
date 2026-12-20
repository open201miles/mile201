import pytest
from test_agent_runs import _agent, _app, _finished, _start, _task, model_server, workspace  # noqa: F401
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS

from mile201.adapters import AdapterRegistry
from mile201.agent_memory import AgentMemory

pytest.importorskip("miles201_chat")
pytest.importorskip("usmc")


def _url(agent):
    return f"/api/agents/system-blueprint-{agent}/memory"


def test_an_agent_reads_only_its_own_notes_at_every_run(workspace):  # noqa: F811
    with model_server() as (config, calls, _), local_client(_app(workspace, config)) as client:
        headers = device_headers(client)
        agent = _agent(client, headers)
        other = _agent(client, headers, name="other", title="Other")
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
    load = AdapterRegistry.get_loaded_module
    monkeypatch.setattr(AdapterRegistry, "get_loaded_module", lambda self, name: None if name == "usmc" else load(self, name))
    with model_server() as (config, _, _), local_client(_app(workspace, config)) as client:
        headers = device_headers(client)
        agent = _agent(client, headers)
        missing = client.get(_url(agent), headers=headers)
        assert (missing.status_code, missing.json()["detail"]) == (503, "agent_memory_module_unavailable")
        _task(client, headers, "Zusammenfassen", f"system-blueprint-{agent}")
        run = _finished(client, headers, agent, _start(client, headers, agent))
        assert run["execution"]["state"] == "completed"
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
        AgentMemory(client.app.state.db.path, client.app.state.adapters).path.write_bytes(b"not a database" * 100)
        _task(client, headers, "Zusammenfassen", f"system-blueprint-{agent}")
        run = _finished(client, headers, agent, _start(client, headers, agent))
        assert run["execution"]["error_code"] == "agent_run_memory_unavailable" and calls == []
