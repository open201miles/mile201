import json
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from test_app import local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app
from mile201.cli import main
from mile201.db import SCHEMA_VERSION
from mile201.gui_chat import GuiChatConfig

TOKEN = "gui-chat-test-token-with-at-least-32-characters"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CHAT_ID = "slot:buddha_chat:" + "a" * 32
OTHER_ID = "slot:buddha_chat:" + "b" * 32
READY = "/api/chat-control/readiness"
CHAT = "/api/chat-control/chat"


@contextmanager
def local_provider():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def respond(self, code, document):
            payload = json.dumps(document).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            calls.append(("GET", self.path, None))
            self.respond(200, {"data": [{"id": "test-model"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(("POST", self.path, body))
            prompt = body["messages"][-1]["content"]
            if prompt == "no service":
                self.respond(503, {})
                return
            message = {"content": f"model reply to {prompt}"}
            if prompt == "tool please":
                message["tool_calls"] = [{"type": "function"}]
            if prompt == "empty":
                message["content"] = " "
            self.respond(200, {"choices": [{"message": message}]})

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield GuiChatConfig(f"http://127.0.0.1:{server.server_port}/v1", "test-model"), calls
        finally:
            server.shutdown()
            thread.join()


def send(client, chat_id=CHAT_ID, prompt="first", **fields):
    return client.post(CHAT, headers=AUTH, json={"chat_id": chat_id, "prompt": prompt, **fields})


def test_native_gui_chat_persists_only_model_turns_and_separates_ids(tmp_path, monkeypatch):
    pytest.importorskip("miles201_chat")
    with local_provider() as (config, calls):
        monkeypatch.setenv("MILE201_AUTH_TOKEN", TOKEN)
        monkeypatch.setenv("MILE201_GUI_CHAT_BASE_URL", config.base_url)
        monkeypatch.setenv("MILE201_GUI_CHAT_MODEL", config.model)
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("NO_PROXY", "")
        with local_client(create_app(workspace=tmp_path, device_auth=False)) as client:
            assert calls == []
            assert client.get(READY, params={"chat_id": CHAT_ID}).status_code == 401
            assert client.post(CHAT, json={"chat_id": CHAT_ID, "prompt": "first"}).status_code == 401
            assert client.get(READY, params={"chat_id": CHAT_ID}, headers={"Authorization": "Bearer wrong"}).status_code == 401
            assert send(client, chat_id="agent:13:chat", agent_id=13).status_code == 422
            assert send(client, agent_id=13).status_code == 422
            assert send(client, agent_id=None).status_code == 422
            assert send(client, slot="buddha_chat").status_code == 422
            assert send(client, chat_id=CHAT_ID.replace("buddha_chat", "worker_background")).status_code == 422
            assert client.get(READY, params={"chat_id": CHAT_ID, "slot": "buddha_chat"}, headers=AUTH).status_code == 422
            assert calls == []
            state = client.get(READY, params={"chat_id": CHAT_ID}, headers=AUTH).json()
            assert state["readiness_state"] == "ready"
            assert state["load_required"] is False
            assert send(client).json() == {"ok": True, "chat_id": CHAT_ID, "answer": "model reply to first"}
            assert send(client, chat_id=OTHER_ID, prompt="another chat").status_code == 200
            assert calls[-1][2]["messages"][-1] == {"role": "user", "content": "another chat"}
            assert "tools" not in calls[-1][2]
            assert all(msg["content"] != "first" for msg in calls[-1][2]["messages"])
            for prompt in ("no service", "tool please", "empty"):
                result = send(client, prompt=prompt)
                assert result.status_code == 502
                assert "answer" not in result.json()
            assert client.get("/api/history", params={"chat_id": CHAT_ID}, headers=AUTH).json()["messages"] == []

        with local_client(create_app(workspace=tmp_path, device_auth=False)) as client:
            assert send(client, prompt="follow-up").json()["answer"] == "model reply to follow-up"
            assert [msg["content"] for msg in calls[-1][2]["messages"][1:]] == [
                "first", "model reply to first", "follow-up",
            ]
            assert calls[-1][2]["model"] == "test-model"

        with local_client(create_app(workspace=tmp_path, auth_token="rotated-" + TOKEN, device_auth=False)) as client:
            count = len(calls)
            assert client.get(
                READY, params={"chat_id": CHAT_ID}, headers={"Authorization": "Bearer rotated-" + TOKEN},
            ).status_code == 409
            assert len(calls) == count


def test_chat_readiness_and_send_report_unconfigured_or_missing_adapter(tmp_path, monkeypatch):
    monkeypatch.delenv("MILE201_GUI_CHAT_BASE_URL", raising=False)
    monkeypatch.delenv("MILE201_GUI_CHAT_MODEL", raising=False)
    registry = AdapterRegistry(specs=())
    with local_provider() as (config, calls):
        for configured, reason in ((None, "gui_chat_provider_not_configured"), (config, "gui_chat_library_unavailable")):
            app = create_app(
                workspace=tmp_path, auth_token=TOKEN, gui_chat_config=configured, adapters=registry, device_auth=False,
            )
            with local_client(app) as client:
                state = client.get(READY, params={"chat_id": CHAT_ID}, headers=AUTH).json()
                assert state["readiness_state"] == "unavailable"
                assert state["reason_code"] == reason
                assert send(client).json() == {"detail": reason}
                assert send(client).status_code == 503
                legacy = client.post("/api/chat", headers=AUTH, json={"prompt": "Still accepted"})
                assert legacy.status_code == 200
                assert legacy.json()["degraded"] is True
        with TestClient(app, client=("192.0.2.10", 50000)) as client:
            assert send(client).status_code == 403
        assert calls == []


def test_gui_chat_migrates_existing_db_and_rejects_concurrent_commit(tmp_path):
    path = tmp_path / "mile201.db"
    app = create_app(db_path=path)
    db = app.state.db
    db.create_session(session_id="original")
    db.append_message("original", role="user", content="Original history")
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE gui_chat_turns")
        conn.execute("DROP TABLE device_credentials")
        conn.execute("DROP TABLE device_pairings")
        conn.execute("DELETE FROM schema_migrations WHERE version>1")
        conn.execute("PRAGMA user_version=1")
    db = create_app(db_path=path).state.db
    assert db.health_check()["schema_version"] == SCHEMA_VERSION
    assert db.list_messages("original")[0]["content"] == "Original history"
    assert db.save_gui_chat_turn(CHAT_ID, 1, "configured", "one", "reply")
    assert not db.save_gui_chat_turn(CHAT_ID, 1, "different", "second", "should not commit")
    assert db.read_gui_chat_turns(CHAT_ID, limit=1)[0]["prompt"] == "one"


@pytest.mark.parametrize("base_url", [
    "https://example.test/v1",
    "http://example.test:8080/v1",
    "http://localhost:8080/v1",
    "http://user:pass@127.0.0.1:8080/v1",
])
def test_serve_rejects_external_or_ambiguous_model_addresses_before_db(tmp_path, base_url):
    path = tmp_path / "uncreated.db"
    assert main(["serve", "--db", str(path), "--gui-chat-base-url", base_url, "--gui-chat-model", "test-model"]) == 1
    assert not path.exists()


def test_serve_rejects_non_loopback_bind_when_gui_chat_is_enabled(tmp_path):
    path = tmp_path / "uncreated.db"
    assert main([
        "serve", "--db", str(path), "--host", "0.0.0.0", "--gui-chat-base-url", "http://127.0.0.1:26421/v1",
        "--gui-chat-model", "test-model",
    ]) == 1
    assert not path.exists()
