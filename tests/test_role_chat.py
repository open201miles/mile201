import pytest
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_gui_chat import CHAT, CHAT_ID, READY, local_provider
from test_roles import MODULE, _module

from mile201.app import create_app

HISTORY = "/api/chat-control/history"
MODELS = "/api/system/workers/models"


def _save(client, headers, persona, *, name="review-documentation", expected=0, **execution):
    """Save one role version and return its ID with the chat slot the host advertises."""
    response = client.post(BLUEPRINTS, headers=headers, json=_payload(
        name=name, persona_prompt=persona, expected_version=expected, governance={"tool_whitelist": ["do-not-run"]},
        contractus={"execution": {"backend": "ollama", "model": "test-model", **execution}},
    ))
    assert response.status_code == 200
    blueprint_id = response.json()["id"]
    return blueprint_id, client.get(f"{BLUEPRINTS}/{blueprint_id}", headers=headers).json()["chat_slot_id"]


def _chat(slot, nonce="a"):
    return f"slot:{slot}:{nonce * 32}"


def _turn(client, headers, chat_id, prompt, **extra):
    return client.post(CHAT, headers=headers, json={"chat_id": chat_id, "prompt": prompt, **extra})


def test_role_chat_keeps_version_device_and_general_chat_apart(tmp_path):
    pytest.importorskip("miles201_chat")
    _, commit = _module(tmp_path)
    with local_provider() as (config, calls):
        with local_client(create_app(workspace=tmp_path, gui_chat_config=config,
                                     role_module_pins=(f"{MODULE}={commit}",))) as client:
            alice, bob = device_headers(client), device_headers(client)
            assert client.get(MODELS, params={"backend": "ollama"}).status_code == 401
            assert client.get(MODELS, headers=alice, params={"backend": "lmstudio"}).json()["models"] == []
            assert calls == []
            assert client.get(MODELS, headers=alice, params={"backend": "ollama"}).json() == {
                "models": ["test-model"], "available": True, "reason_code": None,
            }
            blueprint_id, slot = _save(client, alice, "First role version.")
            chat_id = _chat(slot)
            assert slot == f"module-role-{blueprint_id}-v1"
            assert client.get(READY, headers=alice, params={"chat_id": chat_id}).json()["ok"] is True
            assert _turn(client, {}, chat_id, "Anonymous").status_code == 401
            assert _turn(client, bob, chat_id, "Wrong device").status_code == 404
            assert client.get(READY, headers=bob, params={"chat_id": chat_id}).status_code == 404
            assert client.get(HISTORY, headers=bob, params={"slot_id": slot}).status_code == 404
            assert _turn(client, alice, chat_id, "Extra agent", agent_id=11).status_code == 422
            assert all(method != "POST" for method, *_ in calls)

            assert _turn(client, alice, chat_id, "Role dialogue").json()["answer"] == "model reply to Role dialogue"
            sent = calls[-1][2]
            assert sent["model"] == "test-model" and "tools" not in sent
            assert "First role version." in sent["messages"][0]["content"]
            assert _turn(client, alice, chat_id, "tool please").json() == {"detail": "gui_chat_model_requested_tools"}

            # The published chat page accepts only general chats in the default list.
            assert client.get(HISTORY, headers=alice).json()["sessions"] == []
            listed, = client.get(HISTORY, headers=alice, params={"slot_id": slot}).json()["sessions"]
            assert listed["chat_id"] == chat_id and listed["turn_count"] == 1
            assert client.get(HISTORY, headers=alice, params={"slot_id": slot, "chat_id": chat_id}).status_code == 422
            assert client.get(HISTORY, headers=alice, params={"slot_id": "worker_background"}).status_code == 422

            _, next_slot = _save(client, alice, "Second role version.", expected=1)
            assert next_slot == f"module-role-{blueprint_id}-v2"
            assert _turn(client, alice, _chat(next_slot), "New version").status_code == 200
            assert "Second role version." in calls[-1][2]["messages"][0]["content"]
            assert all("Role dialogue" not in message["content"] for message in calls[-1][2]["messages"])
            assert _turn(client, alice, CHAT_ID, "General").status_code == 200
            # The history page finds the chats of every version of the role, and only for their device.
            past = "/api/agent-history/sessions"
            assert client.get(past, headers=alice).json()["total"] == 3
            of_role = client.get(past, headers=alice, params={"agent_id": blueprint_id}).json()["sessions"]
            assert {row["chat_id"] for row in of_role} == {chat_id, _chat(next_slot)}
            assert {row["agent_id"] for row in of_role} == {blueprint_id}
            assert client.get(past, headers=bob, params={"agent_id": blueprint_id}).json()["sessions"] == []
            assert "role version." not in calls[-1][2]["messages"][0]["content"]

        # A missing receipt is not a new grant. History survives and the same verified pin can resume.
        previous = len(calls)
        with local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as unbound:
            denied = _turn(unbound, alice, chat_id, "No verified source")
            assert denied.status_code == 409 and denied.json()["detail"] == "agent_role_source_unavailable"
            assert len(calls) == previous
            turns = unbound.get(HISTORY, headers=alice, params={"chat_id": chat_id}).json()["turns"]
            assert [turn["prompt"] for turn in turns] == ["Role dialogue"]
        with local_client(create_app(workspace=tmp_path, gui_chat_config=config,
                                     role_module_pins=(f"{MODULE}={commit}",))) as restarted:
            assert _turn(restarted, alice, chat_id, "After restart").status_code == 200
            assert "First role version." in calls[-1][2]["messages"][0]["content"]
            assert [message["content"] for message in calls[-1][2]["messages"][1:]] == [
                "Role dialogue", "model reply to Role dialogue", "After restart",
            ]
            assert restarted.delete(f"{BLUEPRINTS}/{blueprint_id}?expected_version=2", headers=alice).status_code == 200
            assert _turn(restarted, alice, chat_id, "After deletion").status_code == 404
            turns = restarted.get(HISTORY, headers=alice, params={"chat_id": chat_id}).json()["turns"]
            assert [turn["prompt"] for turn in turns] == ["Role dialogue", "After restart"]


def test_role_chat_refuses_other_providers_before_contacting_the_model(tmp_path):
    pytest.importorskip("miles201_chat")
    _, commit = _module(tmp_path)
    cases = (
        ({"backend": "openai"}, "blueprint_local_model_not_configured"),
        ({"model_fallbacks": [{"backend": "openai", "model": "remote"}]}, "blueprint_local_fallbacks_not_supported"),
        ({"persona": "x" * 24_000}, "blueprint_role_prompt_exceeds_chat_context"),
    )
    with local_provider() as (config, calls):
        with local_client(create_app(workspace=tmp_path, gui_chat_config=config,
                                     role_module_pins=(f"{MODULE}={commit}",))) as client:
            auth = device_headers(client)
            for index, (execution, reason) in enumerate(cases):
                persona = execution.pop("persona", "Role text.")
                _, slot = _save(client, auth, persona, name=f"case-{index}", **execution)
                state = client.get(READY, headers=auth, params={"chat_id": _chat(slot)}).json()
                assert state["ok"] is False and state["reason_code"] == reason
                refused = _turn(client, auth, _chat(slot), "Unsent")
                assert refused.status_code == 409 and refused.json()["detail"] == reason
            assert calls == []


@pytest.mark.parametrize("change,status", [("remove", 409), ("delete", 404), ("logout", 401)])
def test_pending_role_chat_rechecks_after_loading_history(tmp_path, monkeypatch, change, status):
    pytest.importorskip("miles201_chat")
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    repo, commit = _module(tmp_path)
    with local_provider() as (config, calls):
        app = create_app(workspace=tmp_path, gui_chat_config=config, role_module_pins=(f"{MODULE}={commit}",))
        with local_client(app) as client:
            owner = device_headers(client)
            key, slot = _save(client, owner, "Bound role.")
            chat_id = _chat(slot)
            assert _turn(client, owner, chat_id, "First").status_code == 200
            load = app.state.db.read_gui_chat_turns
            reading, resume = Event(), Event()

            def delayed(*args, **kwargs):
                reading.set()
                assert resume.wait(10)
                return load(*args, **kwargs)

            monkeypatch.setattr(app.state.db, "read_gui_chat_turns", delayed)
            with ThreadPoolExecutor(max_workers=1) as pool:
                second = pool.submit(_turn, client, owner, chat_id, "Do not send")
                try:
                    assert reading.wait(10)
                    if change == "remove":
                        repo.rename(tmp_path / "removed")
                    elif change == "delete":
                        assert client.delete(f"{BLUEPRINTS}/{key}?expected_version=1", headers=owner).status_code == 200
                    else:
                        assert client.post("/api/device-auth/logout", headers=owner).status_code == 204
                finally:
                    resume.set()
                response = second.result()
            assert response.status_code == status
            if change == "remove":
                assert response.json()["detail"] == "agent_role_source_removed"
            assert len([1 for method, *_ in calls if method == "POST"]) == 1
            if change != "logout":
                turns = client.get(HISTORY, headers=owner, params={"chat_id": chat_id}).json()["turns"]
                assert [turn["prompt"] for turn in turns] == ["First"]
