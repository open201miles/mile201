from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_roles import MODULE, _module

from mile201.app import create_app, create_control_app
from mile201.gui_chat import GuiChatConfig

AGENTS = "/api/system/core-agents"
CONFIG = GuiChatConfig("http://127.0.0.1:9/v1", "test-model")  # Nothing listens there. Setting up an agent must not call it.


def _setup(client, headers, blueprint_id, *, expected=1, version=None, **execution):
    version = version or client.get(AGENTS, headers=headers).json()["configuration_version"]
    return client.post(f"{BLUEPRINTS}/{blueprint_id}/materialize", headers=headers, json={
        "expected_version": expected, "configuration_version": version,
        "execution": {"backend": "ollama", "model": "test-model", "mode": "safe", **execution},
    })


def test_agent_profile_is_private_versioned_and_never_claims_to_run(tmp_path):
    _, commit = _module(tmp_path)
    with local_client(create_app(workspace=tmp_path, gui_chat_config=CONFIG,
                                 role_module_pins=(f"{MODULE}={commit}",))) as client:
        owner, peer = device_headers(client), device_headers(client)
        assert client.get(AGENTS).status_code == 401
        before = client.get(AGENTS, headers=owner).json()
        assert before["agents"] == [] and before["schema"] == "bach.core-system-agents.v1"
        saved = client.post(BLUEPRINTS, headers=owner, json=_payload()).json()
        blueprint = f"{BLUEPRINTS}/{saved['id']}"
        assert "instance" not in client.get(blueprint, headers=owner).json()

        assert client.post(f"{blueprint}/materialize", json={}).status_code == 401
        assert _setup(client, peer, saved["id"]).status_code == 404
        for changes, reason in (
            ({"mode": "full"}, "agent_profile_safe_local_only"),
            ({"model_fallbacks": [{"backend": "openai", "model": "remote"}]}, "agent_profile_safe_local_only"),
            ({"model": "other-model"}, "agent_profile_local_model_not_configured"),
            ({"base_url": "http://127.0.0.1:1234/v1"}, "agent_profile_execution_fields_not_supported"),
        ):
            refused = _setup(client, owner, saved["id"], **changes)
            assert refused.status_code == 422 and refused.json()["detail"] == reason
        assert client.get(AGENTS, headers=owner).json() == before

        created = _setup(client, owner, saved["id"]).json()
        listing = client.get(AGENTS, headers=owner).json()
        agent, = listing["agents"]
        assert created["worker_started"] is False and created["slot_id"] == agent["id"] == f"system-blueprint-{saved['id']}"
        assert created["configuration_version"] == listing["configuration_version"] != before["configuration_version"]
        assert (agent["backend"], agent["model"], agent["model_fallbacks"]) == ("ollama", "test-model", [])
        assert agent["runtime_verified"] is False and agent["enabled"] is False
        assert agent["running"] is None and agent["living"] is None and agent["deletable"] is True
        assert agent["runtime_reason_code"] in ("agent_run_role_not_permitted", "gui_chat_library_unavailable")  # This role has no permitted kind.
        assert client.get(blueprint, headers=owner).json()["instance"] == agent
        assert client.get(BLUEPRINTS, headers=owner).json()["blueprints"][0]["instance"] == agent
        assert client.get(AGENTS, headers=peer).json()["agents"] == []
        slots = client.get("/api/slots", headers=owner).json()["slots"]
        with local_client(create_control_app(db=client.app.state.db)) as control:
            assert control.get("/api/slots", headers=owner).json()["slots"] == slots
        assert slots.pop(agent["id"]) == {"name": agent["name"], "backend": "ollama", "model": "test-model",
                                          "mode": "safe", "enabled": False}
        assert slots == client.get("/api/slots", headers=peer).json()["slots"]  # The shared slots stay as they were.
        assert _setup(client, owner, saved["id"], version=before["configuration_version"]).status_code == 409

        # An edited role leaves the agent on its old version until it is updated explicitly.
        edit = _payload(title="Second version", expected_version=1)
        assert client.post(BLUEPRINTS, headers=owner, json=edit).json()["version"] == 2
        assert client.get(AGENTS, headers=owner).json()["agents"] == [agent]
        assert _setup(client, owner, saved["id"]).status_code == 409
        assert _setup(client, owner, saved["id"], expected=2).json()["profile_version"] == 2

    with local_client(create_app(workspace=tmp_path)) as restarted:  # No module source and no local model.
        agent, = restarted.get(AGENTS, headers=owner).json()["agents"]
        assert (agent["name"], agent["blueprint_version"], agent["profile_version"]) == ("Second version", 2, 2)
        assert _setup(restarted, owner, saved["id"], expected=2).status_code == 503
        # Deleting the role removes its agent as well.
        assert restarted.delete(f"{blueprint}?expected_version=2", headers=owner).status_code == 200
        assert restarted.get(AGENTS, headers=owner).json()["agents"] == []
