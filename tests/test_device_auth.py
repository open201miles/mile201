import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from test_app import device_headers, local_client
from test_gui_chat import CHAT, CHAT_ID, local_provider

from mile201.app import create_app, create_control_app
from mile201.cli import main
from mile201.db import Mile201DB
from mile201.device_auth import PAIRING_TTL, create_pairing_code

ORIGIN = "http://127.0.0.1:8000"
ENROLL = "/api/device-auth/enroll"


def _enroll(client, code, label="Browser", origin=ORIGIN):
    return client.post(ENROLL, headers={"Origin": origin}, json={"code": code, "label": label})


def test_default_protected_surface_pairs_only_with_local_operator_code(tmp_path, monkeypatch):
    monkeypatch.setenv("MILE201_AUTH_TOKEN", "old-shared-token")
    app = create_app(workspace=tmp_path, device_auth=True)
    with local_client(app) as client:
        assert client.get("/health").json() == {"status": "ok", "service": "mile201"}
        assert client.get("/", headers={"Accept": "application/json"}).json() == {"service": "mile201"}
        dashboard = client.get("/token-dashboard")
        assert dashboard.status_code == 200 and "Gerätezugang" in dashboard.text
        assert dashboard.headers["Cache-Control"] == "no-store"
        assert "frame-ancestors 'none'" in dashboard.headers["Content-Security-Policy"]
        assert "bach_device_token" in client.get("/token-dashboard.js").text

        for path in ("/api/tasks", "/api/status", "/api/gui/capabilities", "/api/history?chat_id=x",
                     "/api/chat/sessions", "/api/kv/runtime.slots", "/api/slots", "/api/permissions"):
            result = client.get(path, headers={"Authorization": "Bearer old-shared-token", "Origin": ORIGIN})
            assert result.status_code == 401
            assert result.headers["X-GUI-Auth-Mode"] == "device"
        assert client.post("/api/tasks", json={"title": "Blocked"}).status_code == 401
        code = create_pairing_code(app.state.db)
        assert client.get(ENROLL).status_code == 401
        assert _enroll(client, code, origin="http://outside.test").status_code == 403
        rejected = _enroll(client, code, label={"bad": "input"})
        assert rejected.status_code == 422 and code not in rejected.text
        assert client.post(ENROLL, headers={"Origin": ORIGIN}, content="a" * 5000).status_code == 415

        registered = _enroll(client, code)
        assert registered.status_code == 201
        assert registered.headers["Cache-Control"] == "no-store"
        device = registered.json()
        token = device["token"]
        assert code not in registered.text and token.startswith("m201d_")
        assert _enroll(client, code).status_code == 403
        auth = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/device-auth/me", headers=auth).json() == {"id": device["id"], "label": "Browser"}
        caps = client.get("/api/gui/capabilities", headers=auth).json()
        assert next(row for row in caps["endpoints"] if row["path"] == "/api/status")["auth"] == "device-bearer"

        control = create_control_app(db=app.state.db, device_auth=True)
        with local_client(control) as tray:
            assert tray.get("/health").json() == {"status": "ok", "service": "mile201"}
            assert tray.post("/api/model", json={"model": "chosen"}).status_code == 401
            assert tray.post("/api/model", json={"model": "chosen"}, headers=auth).status_code == 200
            assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
            assert tray.get("/api/status", headers=auth).status_code == 401
        assert client.get("/api/device-auth/me", headers=auth).status_code == 401
        with sqlite3.connect(app.state.db.path) as conn:
            persisted = conn.execute("SELECT digest, revoked_at FROM device_credentials").fetchone()
            assert persisted[0] != token and len(persisted[0]) == 64 and persisted[1]


def test_host_and_database_fail_closed_without_fallback(tmp_path):
    app = create_app(workspace=tmp_path, device_auth=True)
    with TestClient(app, base_url="http://attacker.test:8000", client=("127.0.0.1", 50000)) as client:
        assert client.get("/token-dashboard").status_code == 403
    with TestClient(app, base_url=ORIGIN, client=("192.0.2.10", 50000)) as client:
        assert client.get("/health", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
    with local_client(app) as client:
        auth = device_headers(client)
        with sqlite3.connect(app.state.db.path) as conn:
            conn.execute("DROP TABLE device_credentials")
        assert client.get("/health").status_code == 503
        error = client.get("/api/tasks", headers=auth)
        assert error.status_code == 503
        assert error.json() == {"detail": "device_auth_unavailable"}
        assert client.get("/api/tasks").status_code == 401


def test_pairing_code_expires_and_is_claimed_atomically(tmp_path, monkeypatch):
    app = create_app(workspace=tmp_path, device_auth=True)
    db = app.state.db
    expired = create_pairing_code(db)
    later = time.time() + PAIRING_TTL + 1
    monkeypatch.setattr("mile201.device_auth.time.time", lambda: later)
    with local_client(app) as client:
        assert _enroll(client, expired).status_code == 403
    code = create_pairing_code(db)

    def claim(label):
        with local_client(app) as client:
            return _enroll(client, code, label=label).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, ("First", "Second"))) == [201, 403]
    assert len(db.list_devices()) == 1


def test_device_ids_partition_native_and_legacy_chat_even_after_restart(tmp_path):
    pytest.importorskip("miles201_chat")
    with local_provider() as (config, calls):
        app = create_app(workspace=tmp_path, device_auth=True, gui_chat_config=config)
        with local_client(app) as client:
            first = device_headers(client)
            second = device_headers(client)
            for auth, phrase in ((first, "first device"), (second, "second device")):
                body = {"chat_id": CHAT_ID, "prompt": phrase}
                answer = client.post(CHAT, headers=auth, json=body)
                assert answer.json() == {"ok": True, "chat_id": CHAT_ID, "answer": "model reply to " + phrase}
                assert len(calls[-1][2]["messages"]) == 2
                assert client.post("/api/chat", headers=auth, json=body).status_code == 200
            assert client.post("/api/chat/sessions", headers=first, json={"id": "private-first"}).status_code == 201
            assert client.get("/api/chat/sessions/private-first", headers=second).status_code == 404
            assert [row["id"] for row in client.get("/api/chat/sessions", headers=second).json()["sessions"]] == [CHAT_ID]
            assert client.get("/api/history", params={"chat_id": CHAT_ID}, headers=second).json()["messages"][0]["content"] == "second device"
            assert client.get("/api/chat/sessions", headers=first).json()["total"] == 2
        with local_client(create_app(workspace=tmp_path, device_auth=True, gui_chat_config=config)) as restarted:
            turn = restarted.post(CHAT, headers=first, json={"chat_id": CHAT_ID, "prompt": "follow-up"})
            assert turn.status_code == 200
            assert [row["content"] for row in calls[-1][2]["messages"][1:]] == [
                "first device", "model reply to first device", "follow-up",
            ]


def test_pair_and_revoke_operator_cli_do_not_expose_credentials_in_machine_output(tmp_path, monkeypatch, capsys):
    app = create_app(workspace=tmp_path, device_auth=True)
    base = ["devices"]
    workspace = ["--workspace", str(tmp_path)]
    assert main([*base, "pair", *workspace]) == 1
    assert "m201p_" not in capsys.readouterr().out
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    assert main([*base, "pair", *workspace]) == 0
    code = re.search(r"m201p_[A-Za-z0-9_-]{43}", capsys.readouterr().out).group(0)
    with local_client(app) as client:
        device = _enroll(client, code).json()
        assert main([*base, "list", *workspace]) == 0
        listing = capsys.readouterr().out
        assert device["id"] in listing and device["token"] not in listing and code not in listing
        assert main([*base, "revoke", device["id"], *workspace]) == 0
        assert client.get("/api/tasks", headers={"Authorization": f"Bearer {device['token']}"}).status_code == 401


def test_device_operator_explicit_workspace_and_db_override_inherited_database(tmp_path, monkeypatch, capsys):
    workspace_db = Mile201DB(db_path=tmp_path / "actual" / "state" / "mile201.db")
    inherited = Mile201DB(db_path=tmp_path / "other" / "mile201.db")
    for db in (workspace_db, inherited):
        db.init()
    monkeypatch.setenv("MILE201_DB_PATH", str(inherited.path))
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    workspace = ["--workspace", str(tmp_path / "actual")]
    assert main(["devices", "pair", *workspace]) == 0
    passcode = re.search(r"m201p_[A-Za-z0-9_-]{43}", capsys.readouterr().out).group(0)
    with local_client(create_app(db=inherited)) as other, local_client(create_app(workspace=tmp_path / "actual")) as actual:
        assert _enroll(other, passcode).status_code == 403
        enrolled = _enroll(actual, passcode).json()
        assert main(["devices", "revoke", enrolled["id"], *workspace, "--db", str(inherited.path)]) == 1
        assert main(["devices", "revoke", enrolled["id"], *workspace]) == 0


def test_explicit_legacy_mode_requires_token_and_rejects_gui(tmp_path, monkeypatch):
    monkeypatch.delenv("MILE201_AUTH_TOKEN", raising=False)
    assert main(["serve", "--legacy-local-auth", "--workspace", str(tmp_path)]) == 1
    assert not (tmp_path / "state").exists()
    app = create_app(workspace=tmp_path, device_auth=False, auth_token="local-legacy-token")
    with local_client(app) as client:
        assert client.get("/api/tasks").status_code == 401
        assert client.get("/api/tasks", headers={"Authorization": "Bearer local-legacy-token"}).status_code == 200
        assert client.get("/token-dashboard").status_code == 404
