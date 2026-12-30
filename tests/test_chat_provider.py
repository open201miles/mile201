import pytest
from test_agent_profiles import _setup
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_gui_chat import CHAT, CHAT_ID, READY, local_provider

import mile201.gui_chat as gui_chat
from mile201.app import create_app

PROVIDER = "/api/chat-provider"
CHOICE = {"backend": "ollama", "model": "test-model"}


@pytest.fixture
def ollama(monkeypatch):
    for name in ("BASE_URL", "MODEL", "BACKEND"):
        monkeypatch.delenv(f"MILE201_GUI_CHAT_{name}", raising=False)
    with local_provider() as (config, calls):
        monkeypatch.setitem(gui_chat.DEFAULT_URLS, "ollama", config.base_url)
        monkeypatch.setitem(gui_chat.DEFAULT_URLS, "lmstudio", "http://127.0.0.1:9/v1")  # Nothing answers there.
        yield config, calls


def _reason(client, auth):
    return client.get(READY, params={"chat_id": CHAT_ID}, headers=auth).json()["reason_code"]


def test_a_model_chosen_in_the_gui_works_at_once_and_after_a_restart(tmp_path, ollama):
    pytest.importorskip("miles201_chat")
    with local_client(create_app(workspace=tmp_path)) as client:
        assert client.get(PROVIDER).status_code == 401
        assert client.put(PROVIDER, json=CHOICE).status_code == 401
        auth = device_headers(client)
        assert client.get(PROVIDER, headers=auth).json() == {
            "schema": "mile201.chat-provider.v1", "editable": True, "selected": None, "available": False,
            "reason_code": "gui_chat_provider_not_configured",
            "backends": [{"id": "ollama", "reachable": True, "models": ["test-model"]},
                         {"id": "lmstudio", "reachable": False, "models": []}],
        }
        assert _reason(client, auth) == "gui_chat_provider_not_configured"

        chosen = client.put(PROVIDER, headers=auth, json=CHOICE).json()
        assert chosen["selected"] == CHOICE and chosen["available"] and chosen["reason_code"] is None
        assert _reason(client, auth) is None
        turn = client.post(CHAT, headers=auth, json={"chat_id": CHAT_ID, "prompt": "first"})
        assert turn.json()["answer"] == "model reply to first"
        offered = client.get("/api/system/workers/models", params={"backend": "ollama"}, headers=auth).json()
        assert offered["models"] == ["test-model"]
        assert client.get("/api/system/core-agents", headers=auth).json()["runtime_verified"] is True
        capabilities = client.get("/api/gui/capabilities", headers=auth).json()
        assert next(page for page in capabilities["pages"] if page["id"] == "chat")["status"] == "configured"

    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        assert client.get(PROVIDER, headers=auth).json()["selected"] == CHOICE
        assert client.post(CHAT, headers=auth, json={"chat_id": CHAT_ID, "prompt": "again"}).status_code == 200
        assert client.delete(PROVIDER, headers=auth).json()["selected"] is None
        assert client.post(CHAT, headers=auth, json={"chat_id": CHAT_ID, "prompt": "gone"}).status_code == 503
        assert client.get("/api/system/core-agents", headers=auth).json()["runtime_verified"] is False


def test_chats_roles_and_agents_go_on_after_another_model_is_chosen(tmp_path, ollama, monkeypatch):
    pytest.importorskip("miles201_chat")
    _, calls = ollama
    offered = ["test-model", "new-model"]

    async def models(_url):
        return offered

    monkeypatch.setattr(gui_chat, "list_models", models)
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        client.put(PROVIDER, headers=auth, json=CHOICE)
        role = _payload(name="helfer", title="Helfer", persona_role="task_worker", module_role_origin=None,
                        contractus={"execution": {"backend": "ollama", "model": "test-model"}})
        agent = client.post(BLUEPRINTS, headers=auth, json=role).json()["id"]
        assert _setup(client, auth, agent).status_code == 200
        chats = (CHAT_ID, f"slot:module-role-{agent}-v1:" + "e" * 32)
        for chat_id in chats:
            assert client.post(CHAT, headers=auth, json={"chat_id": chat_id, "prompt": "first"}).status_code == 200

        assert client.put(PROVIDER, headers=auth, json={**CHOICE, "model": "new-model"}).json()["available"] is True
        for chat_id in chats:
            assert client.get(READY, params={"chat_id": chat_id}, headers=auth).json()["ok"] is True
            assert client.post(CHAT, headers=auth, json={"chat_id": chat_id, "prompt": "second"}).status_code == 200
            assert calls[-1][2]["model"] == "new-model"
            assert [message["content"] for message in calls[-1][2]["messages"]][-3:] == ["first", "model reply to first", "second"]
        listed, = client.get("/api/system/core-agents", headers=auth).json()["agents"]
        assert (listed["model"], listed["runtime_verified"], listed["profile_version"]) == ("new-model", True, 1)


def test_only_a_model_the_local_provider_offers_can_be_chosen(tmp_path, ollama):
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        for body, code in (
            ({"backend": "lmstudio", "model": "test-model"}, 503),
            ({"backend": "ollama", "model": "other-model"}, 422),
            ({"backend": "openai", "model": "test-model"}, 422),
            ({"backend": "ollama", "model": ""}, 422),
            ({**CHOICE, "base_url": "http://192.0.2.1/v1"}, 422),  # The address cannot be set here.
        ):
            assert client.put(PROVIDER, headers=auth, json=body).status_code == code
        assert client.get(PROVIDER, headers=auth).json()["selected"] is None


def test_a_model_set_by_the_start_command_stays_and_a_damaged_choice_is_ignored(tmp_path, ollama):
    config, _ = ollama
    with local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as client:
        auth = device_headers(client)
        shown = client.get(PROVIDER, headers=auth).json()
        assert shown["editable"] is False and shown["selected"] == CHOICE
        for response in (client.put(PROVIDER, headers=auth, json=CHOICE), client.delete(PROVIDER, headers=auth)):
            assert response.status_code == 409
            assert response.json()["detail"] == "chat_provider_set_by_start_command"
        routes = client.get("/api/gui/capabilities", headers=auth).json()["endpoints"]
        assert [(route["method"], route["available"]) for route in routes if route["path"] == PROVIDER] == [
            ("GET", True), ("PUT", False), ("DELETE", False),
        ]
        store = client.app.state.db
    for damaged in ("text", {"backend": "other", "model": "m"}, {"backend": "ollama"}, {"backend": "ollama", "model": 5}):
        store.set_kv(gui_chat.SAVED_PROVIDER, damaged)
        with local_client(create_app(workspace=tmp_path)) as client:
            assert client.get(PROVIDER, headers=device_headers(client)).json()["selected"] is None


def test_the_tray_routes_show_and_change_the_real_chat_model(tmp_path, ollama):
    def slot(model):
        return {"slot_id": "buddha_chat", "updates": {"model": model}}

    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        assert client.get("/api/models", headers=auth).json() == {"ok": True, "active": "", "models": ["test-model"]}
        for path, body in (("/api/model", {"model": "other"}), ("/api/slots", slot("other")), ("/api/slots", slot(5))):
            assert client.post(path, headers=auth, json=body).status_code == 422
        for path, body in (("/api/model", {"model": "test-model"}), ("/api/slots", slot("test-model"))):
            assert client.post(path, headers=auth, json=body).status_code == 200
            assert client.get(PROVIDER, headers=auth).json()["selected"] == CHOICE
            assert client.get("/api/models", headers=auth).json()["active"] == "test-model"
            status = client.get("/api/status", headers=auth).json()
            assert (status["backend"], status["model"]) == ("ollama", "test-model")
            assert client.delete(PROVIDER, headers=auth).status_code == 200
        assert "model" not in client.get("/api/slots", headers=auth).json()["slots"]["buddha_chat"]

    config, _ = ollama
    with local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as client:
        auth = device_headers(client)
        assert client.get("/api/models", headers=auth).json()["active"] == "test-model"
        assert client.post("/api/model", headers=auth, json={"model": "test-model"}).status_code == 200
        refused = client.post("/api/slots", headers=auth, json=slot("other"))
        assert (refused.status_code, refused.json()["detail"]) == (409, "chat_provider_set_by_start_command")


def test_choosing_a_model_keeps_a_slot_change_made_meanwhile(tmp_path, ollama, monkeypatch):
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        db = client.app.state.db
        db.set_kv("runtime.model", "old-model")
        db.set_kv("runtime.slots", {"buddha_chat": {"model": "old-model", "mode": "safe"}, "buddha_connector": {"enabled": True}})
        assert client.get("/api/slots", headers=auth).json()["slots"]["buddha_chat"] == {"mode": "safe"}
        assert client.get("/api/status", headers=auth).json()["model"] == ""

        async def slow_models(_url):  # Another client switches the connector off while the provider answers.
            db.set_kv("runtime.slots", {**db.get_kv("runtime.slots"), "buddha_connector": {"enabled": False}})
            return ["test-model"]

        monkeypatch.setattr(gui_chat, "list_models", slow_models)
        body = {"slot_id": "buddha_chat", "updates": {"model": "test-model", "mode": "full"}}
        assert client.post("/api/slots", headers=auth, json=body).status_code == 200
        slots = client.get("/api/slots", headers=auth).json()["slots"]
        assert slots["buddha_connector"] == {"enabled": False} and slots["buddha_chat"] == {"mode": "full"}
        assert client.get("/api/status", headers=auth).json()["model"] == "test-model"

@pytest.mark.parametrize("change", ["delete", "replace", "reselect"])
def test_slow_provider_read_follows_the_latest_paired_choice(tmp_path, ollama, monkeypatch, change):
    """A second device changes the selection while the first device waits for the model list."""
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    pytest.importorskip("miles201_chat")
    started, resume = threading.Event(), threading.Event()
    reads = []
    armed = False

    async def models(url):
        if url != gui_chat.DEFAULT_URLS["ollama"]:
            return None
        if not armed:
            return ["test-model"]
        reads.append(url)
        if len(reads) == 1:
            started.set()
            assert await asyncio.to_thread(resume.wait, 10)
            return ["test-model"]
        return ["next-model"] if change == "reselect" and len(reads) > 3 else ["test-model", "next-model"]

    with local_client(create_app(workspace=tmp_path)) as client:
        monkeypatch.setattr(gui_chat, "list_models", models)
        first, second = device_headers(client), device_headers(client)
        assert first != second
        assert client.put(PROVIDER, json=CHOICE, headers=first).status_code == 200
        armed = True
        with ThreadPoolExecutor(max_workers=1) as pool:
            delayed = pool.submit(client.get, PROVIDER, headers=first)
            try:
                assert started.wait(10)
                if change != "replace":
                    assert client.delete(PROVIDER, headers=second).status_code == 200
                if change != "delete":
                    chosen = {**CHOICE, "model": "next-model"} if change == "replace" else CHOICE
                    assert client.put(PROVIDER, json=chosen, headers=second).status_code == 200
            finally:
                resume.set()
            response = delayed.result(timeout=10)
        assert response.status_code == 200
        actual = response.json()
        assert actual == client.get(PROVIDER, headers=second).json()
        if change == "delete":
            assert actual["selected"] is None and actual["reason_code"] == "gui_chat_provider_not_configured"
        elif change == "replace":
            assert actual["selected"] == chosen and actual["available"]
        else:
            assert actual["selected"] == CHOICE and actual["reason_code"] == "gui_chat_model_unavailable"
        assert not ollama[1]

def test_repeated_reselection_stops_a_provider_read_after_one_retry(tmp_path, ollama, monkeypatch):
    """Even a reset to the same selection invalidates the probe that is in flight."""
    checks = []
    original = gui_chat.ChatProvider.url

    async def models(url):
        return ["test-model"] if url == gui_chat.DEFAULT_URLS["ollama"] else None

    def change_during_probe(provider, backend):
        if backend == "ollama":
            checks.append(backend)
            if len(checks) <= 2:
                provider.use(provider.active.config)
        return original(provider, backend)

    with local_client(create_app(workspace=tmp_path)) as client:
        monkeypatch.setattr(gui_chat, "list_models", models)
        auth = device_headers(client)
        assert client.put(PROVIDER, json=CHOICE, headers=auth).status_code == 200
        monkeypatch.setattr(gui_chat.ChatProvider, "url", change_during_probe)
        response = client.get(PROVIDER, headers=auth)
        assert response.status_code == 409 and response.json() == {"detail": "gui_chat_binding_changed"}
        assert checks == ["ollama", "ollama"]
        assert client.get(PROVIDER, headers=auth).json()["selected"] == CHOICE
        assert not ollama[1]
