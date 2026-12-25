import json
import sqlite3

from test_app import device_headers, local_client

from mile201.agent_history import ROUTES, SAVE_LIMITS
from mile201.app import create_app


def _seed_blueprint_and_run(
    db,
    *,
    device_id: str,
    task_id: int,
    name: str = "worker-one",
    state: str = "completed",
    result: str | None = "Run output.",
    started_at: str = "2026-12-20T10:00:00+00:00",
    finished_at: str | None = "2026-12-20T10:01:00+00:00",
    generation: str = "a" * 32,
    request_id: str = "req-0001",
) -> int:
    with db._lock, db._connect() as conn:
        cur = conn.execute(
            "INSERT INTO device_blueprints (device_id, name, version, deleted) VALUES (?, ?, 1, 0)",
            (device_id, name),
        )
        blueprint_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO device_agent_runs (
                generation, service_instance, blueprint_id, start_request_id,
                task_id, state, error_code, result, started_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                generation, "inst-1", blueprint_id, request_id, task_id, state,
                None if state == "completed" else "agent_run_model_failed",
                result, started_at, finished_at,
            ),
        )
    return blueprint_id


def _save_chat(db, device_id: str, public_chat_id: str, turns: list[tuple[str, str]], binding: str = "secret-binding") -> None:
    stored_id = f"device:{device_id}:{public_chat_id}"
    for seq, (prompt, answer) in enumerate(turns, start=1):
        assert db.save_gui_chat_turn(stored_id, seq, binding, prompt, answer)


def test_history_requires_authentication_and_device(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        for path in ("/api/agent-history/sessions", "/api/agent-history/sessions/2", "/api/agent-history/tasks"):
            resp = client.get(path)
            assert resp.status_code == 401
            assert resp.json() == {"detail": "device_credential_required"}

    with local_client(create_app(workspace=tmp_path / "legacy", device_auth=False, auth_token="secret-token")) as client:
        headers = {"Authorization": "Bearer secret-token"}
        assert client.get("/api/agent-history/sessions").status_code == 401
        for path in ("/api/agent-history/sessions", "/api/agent-history/sessions/2"):
            resp = client.get(path, headers=headers)
            assert resp.status_code == 403
            assert resp.json() == {"detail": "gui_chat_device_required"}
        assert client.get("/api/agent-history/tasks", headers=headers).status_code == 200


def test_capabilities_lists_history_page(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        headers = device_headers(client)
        caps = client.get("/api/gui/capabilities", headers=headers).json()
        page = next(row for row in caps["pages"] if row["id"] == "history")
        assert page == {"id": "history", "path": "/agenten/sessions", "status": "configured", "missing": []}
        paths = {(row["method"], row["path"]): row["available"] for row in caps["endpoints"]}
        assert all(paths[route] is True for route in ROUTES)


def test_chat_turns_and_run_appear_with_detail_and_privacy(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        owner = device_headers(client)
        peer = device_headers(client)
        owner_id = client.get("/api/device-auth/me", headers=owner).json()["id"]
        db = client.app.state.db

        plain_id = f"slot:buddha_chat:{'1' * 32}"
        _save_chat(db, owner_id, plain_id, [("  Hello\n  world  ", "Hi there"), ("Next?", "Answer")])

        task = client.post("/api/tasks", headers=owner, json={"title": "Review README"}).json()["task"]
        blueprint_id = _seed_blueprint_and_run(
            db, device_id=owner_id, task_id=task["id"], state="completed", result="Private agent answer.",
        )

        role_id = f"slot:system-blueprint-{blueprint_id}:{'2' * 32}"
        _save_chat(db, owner_id, role_id, [("Role prompt", "Role reply")])

        listing = client.get("/api/agent-history/sessions", headers=owner)
        assert listing.status_code == 200
        body = listing.json()
        assert body["schema"] == "bach.chat-sessions.v1"
        assert body["source"] == "session_snapshots"
        assert body["snapshot_type"] == "chat-transcript.v1"
        assert body["agent_id"] is None
        assert body["context"] == "global"
        assert body["archive"] == "all"
        assert body["source_filter"] == "all"
        assert body["problems"] is False
        assert body["total"] == 3
        assert body["has_more"] is False
        assert body["save_limits"] == SAVE_LIMITS
        assert "secret-binding" not in listing.text
        assert "device:" not in listing.text

        # Runs come first, then chats ordered by newest turn rowid descending.
        assert [row["source"] for row in body["sessions"]] == ["worker", "user", "user"]
        run_row, role_row, plain_row = body["sessions"]

        assert run_row["id"] % 2 == 1
        assert run_row["chat_id"] == f"system-blueprint-{blueprint_id}"
        assert run_row["context_class"] == "global"
        assert run_row["agent_id"] == blueprint_id
        assert run_row["archived"] is False

        assert role_row["id"] % 2 == 0
        assert role_row["chat_id"] == role_id
        assert role_row["context_class"] == "global"
        assert role_row["agent_id"] == blueprint_id
        assert role_row["created_at"] is None and role_row["updated_at"] is None
        assert role_row["failed_count"] == 0

        assert plain_row["id"] % 2 == 0
        assert plain_row["name"] == "Hello world"
        assert plain_row["chat_id"] == plain_id
        assert plain_row["agent_id"] is None
        assert plain_row["stored_message_count"] == 4
        assert plain_row["created_at"] is None and plain_row["updated_at"] is None

        # Profile view shows only the role chat and runs of that agent.
        prof = client.get("/api/agent-history/sessions", headers=owner, params={"agent_id": blueprint_id}).json()
        assert prof["context"] == "profile" and prof["total"] == 2
        assert all(r["context_class"] == "agent-profile" for r in prof["sessions"])
        assert {r["source"] for r in prof["sessions"]} == {"user", "worker"}

        # Detail view for chat (include_tools accepted, changes nothing; no binding).
        detail = client.get(
            f"/api/agent-history/sessions/{plain_row['id']}",
            headers=owner,
            params={"include_tools": "true"},
        )
        assert detail.status_code == 200
        d = detail.json()
        assert d["schema"] == "bach.chat-session.v1"
        assert d["available_excerpt"] is True
        assert d["system_messages_included"] is False
        assert d["reasoning_included"] is False
        assert d["archived"] is False
        assert d["created_at"] is None and d["updated_at"] is None
        assert "secret-binding" not in json.dumps(d)
        assert [m["role"] for m in d["messages"]] == ["user", "assistant", "user", "assistant"]
        assert [m["index"] for m in d["messages"]] == [0, 1, 2, 3]
        assert all("answer_status" not in m and "completed_task_ids" not in m for m in d["messages"])

        # Detail view for run.
        run_detail = client.get(f"/api/agent-history/sessions/{run_row['id']}", headers=owner).json()
        assert run_detail["messages"][1]["content"] == "Private agent answer."
        assert run_detail["messages"][1]["completed_task_ids"] == [task["id"]]
        assert "answer_status" not in run_detail["messages"][1]

        # Peer device sees nothing and gets 404 for all owner ids.
        peer_list = client.get("/api/agent-history/sessions", headers=peer).json()
        assert peer_list["total"] == 0 and peer_list["sessions"] == []
        for row in body["sessions"]:
            assert client.get(f"/api/agent-history/sessions/{row['id']}", headers=peer).status_code == 404


def test_filters_paging_and_validation(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        owner = device_headers(client)
        owner_id = client.get("/api/device-auth/me", headers=owner).json()["id"]
        db = client.app.state.db

        for i in range(3):
            _save_chat(db, owner_id, f"slot:buddha_chat:{str(i) * 32}", [(f"Prompt {i}", f"Answer {i}")])

        task = client.post("/api/tasks", headers=owner, json={"title": "Blocked work"}).json()["task"]
        _seed_blueprint_and_run(
            db, device_id=owner_id, task_id=task["id"], state="blocked",
            result="Model unavailable.", generation="b" * 32, request_id="req-0002",
        )

        page1 = client.get("/api/agent-history/sessions", headers=owner, params={"offset": 0, "limit": 2}).json()
        page2 = client.get("/api/agent-history/sessions", headers=owner, params={"offset": 2, "limit": 2}).json()
        assert page1["total"] == 4 and len(page1["sessions"]) == 2 and page1["has_more"] is True
        assert page2["total"] == 4 and len(page2["sessions"]) == 2 and page2["has_more"] is False
        assert {r["id"] for r in page1["sessions"]}.isdisjoint({r["id"] for r in page2["sessions"]})

        assert client.get("/api/agent-history/sessions", headers=owner, params={"source": "worker"}).json()["total"] == 1
        assert client.get("/api/agent-history/sessions", headers=owner, params={"source": "user"}).json()["total"] == 3
        assert client.get("/api/agent-history/sessions", headers=owner, params={"source": "buddha"}).json()["total"] == 0
        assert client.get("/api/agent-history/sessions", headers=owner, params={"source": "system"}).json()["total"] == 0
        assert client.get("/api/agent-history/sessions", headers=owner, params={"archive": "archived"}).json()["total"] == 0
        assert client.get("/api/agent-history/sessions", headers=owner, params={"archive": "current"}).json()["total"] == 4
        # Only the blocked run is a problem; chats never are.
        probs = client.get("/api/agent-history/sessions", headers=owner, params={"problems": "true"}).json()
        assert probs["total"] == 1 and probs["sessions"][0]["source"] == "worker"

        for params in ({"source": "chat"}, {"archive": "active"}, {"limit": 0}):
            assert client.get("/api/agent-history/sessions", headers=owner, params=params).status_code == 422
        assert client.get("/api/agent-history/sessions/0", headers=owner).status_code == 422


def test_chat_with_120_turns_returns_newest_200_messages(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        owner = device_headers(client)
        owner_id = client.get("/api/device-auth/me", headers=owner).json()["id"]
        _save_chat(
            client.app.state.db, owner_id, f"slot:buddha_chat:{'9' * 32}",
            [(f"prompt-{i}", f"answer-{i}") for i in range(120)],
        )
        row = client.get("/api/agent-history/sessions", headers=owner).json()["sessions"][0]
        assert row["stored_message_count"] == 240

        detail = client.get(f"/api/agent-history/sessions/{row['id']}", headers=owner).json()
        assert detail["stored_message_count"] == 240
        assert len(detail["messages"]) == 200
        assert detail["messages"][0]["content"] == "prompt-20"
        assert detail["messages"][1]["content"] == "answer-20"
        assert detail["messages"][-2]["content"] == "prompt-119"
        assert detail["messages"][-1]["content"] == "answer-119"
        assert [m["index"] for m in detail["messages"]] == list(range(200))


def test_task_events_contract_filters_and_paging(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        owner = device_headers(client)
        owner_id = client.get("/api/device-auth/me", headers=owner).json()["id"]

        open_task = client.post("/api/tasks", headers=owner, json={"title": "Open task", "status": "open"}).json()["task"]
        done_task = client.post("/api/tasks", headers=owner, json={"title": "Done task", "status": "done"}).json()["task"]
        _seed_blueprint_and_run(
            client.app.state.db, device_id=owner_id, task_id=done_task["id"], state="completed",
            result="SECRET_RESULT_SHOULD_NOT_LEAK", generation="c" * 32, request_id="req-0003",
        )

        resp = client.get("/api/agent-history/tasks", headers=owner)
        assert resp.status_code == 200
        body = resp.json()
        assert body["schema"] == "bach.task-history.v1"
        assert body["source"] == "task_history"
        assert body["actors_included"] is False and body["content_changes_included"] is False
        assert "SECRET_RESULT_SHOULD_NOT_LEAK" not in resp.text
        assert ("c" * 32) not in resp.text and owner_id not in resp.text

        pending_only = client.get("/api/agent-history/tasks", headers=owner, params={"status": "pending"}).json()
        assert pending_only["total"] == 1
        open_event = pending_only["events"][0]
        assert open_event["task_id"] == open_task["id"]
        assert open_event["action"] == "lease_update" and open_event["field"] == "task"
        assert open_event["old_status"] is None and open_event["new_status"] is None

        task_only = client.get(
            "/api/agent-history/tasks", headers=owner, params={"task_id": done_task["id"], "offset": 0, "limit": 1},
        ).json()
        assert task_only["total"] >= 2 and len(task_only["events"]) == 1 and task_only["has_more"] is True

        assert client.get("/api/agent-history/tasks", headers=owner, params={"status": "open"}).status_code == 422
        assert client.get("/api/agent-history/tasks", headers=owner, params={"task_id": 0}).status_code == 422


def test_history_reports_unavailable_when_db_cannot_be_read(tmp_path, monkeypatch):
    with local_client(create_app(workspace=tmp_path)) as client:
        owner = device_headers(client)

        def fail_connect(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(client.app.state.db, "_connect", fail_connect)
        assert client.get("/api/agent-history/sessions", headers=owner).status_code == 503
        assert client.get("/api/agent-history/sessions/2", headers=owner).status_code == 503
        assert client.get("/api/agent-history/tasks", headers=owner).status_code == 503
