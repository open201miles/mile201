"""API tests for mile201 FastAPI host (:8000) and control router (:8081)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

import mile201.adapters as adapters_module
import mile201.app as app_module
from mile201.adapters import PUBLIC_ADAPTER_SPECS, AdapterRegistry, AdapterStatus
from mile201.app import create_app, create_control_app
from mile201.db import Mile201DB
from mile201.device_auth import create_pairing_code
from mile201.gui_dist import GuiDistError


def local_client(app, *, raise_server_exceptions=True):
    return TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000), raise_server_exceptions=raise_server_exceptions)


def device_headers(client):
    response = client.post(
        "/api/device-auth/enroll",
        headers={"Origin": str(client.base_url).rstrip("/")},
        json={"code": create_pairing_code(client.app.state.db), "label": "Fixture device"},
    )
    assert response.status_code == 201
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_core_endpoints_crud_and_sessions(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "mile201.db")
    client = local_client(app)
    client.headers.update(device_headers(client))

    health = client.get("/health")
    assert health.status_code == 200
    h_data = health.json()
    assert h_data["status"] == "ok"
    assert h_data == {"status": "ok", "service": "mile201"}

    status_resp = client.get("/api/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["service"] == "mile201"

    # Tasks GET + POST + PATCH
    empty_tasks = client.get("/api/tasks")
    assert empty_tasks.status_code == 200
    assert empty_tasks.json()["tasks"] == []

    created = client.post(
        "/api/tasks",
        json={"title": "Wire marker bundle", "priority": "high", "tags": ["bundles"]},
    )
    assert created.status_code == 201
    task = created.json()["task"]
    assert task["title"] == "Wire marker bundle"
    assert task["version"] == 1

    patched = client.patch(
        f"/api/tasks/{task['id']}",
        json={"status": "done", "expected_version": 1},
    )
    assert patched.status_code == 200
    assert patched.json()["task"]["status"] == "done"
    assert patched.json()["task"]["version"] == 2

    conflict = client.patch(
        f"/api/tasks/{task['id']}",
        json={"status": "open", "expected_version": 1},
    )
    assert conflict.status_code == 409

    # Modules & Capabilities
    modules = client.get("/api/modules")
    assert modules.status_code == 200
    assert modules.json()["summary"]["total"] == len(PUBLIC_ADAPTER_SPECS)
    assert modules.json()["composition"] == {
        "profile": None,
        "state": "not_configured",
        "all_required_available": None,
        "missing_required": [],
        "reason": "no_profile_specified",
    }

    caps = client.get("/api/gui/capabilities")
    assert caps.status_code == 200
    caps_data = caps.json()
    assert caps_data["schema"] == "mile201.gui.capabilities.v1"
    assert caps_data["gui"]["status"] == "unavailable"
    assert "assistant-core" in caps_data["modules"]

    brand = client.get("/api/gui/brand")
    assert brand.status_code == 200
    assert brand.json()["product"] == "mile201"

    origin = client.get("/api/gui/backend-origin")
    assert origin.status_code == 200
    assert origin.json()["mode"] == "local"
    assert origin.json()["connection_verified"] is True

    # Chat sessions & messages
    sess_resp = client.post(
        "/api/chat/sessions",
        json={"id": "demo-1", "title": "Milestone chat", "mode": "safe"},
    )
    assert sess_resp.status_code == 201

    msg_resp = client.post(
        "/api/chat/sessions/demo-1/messages",
        json={"role": "user", "content": "Verify persistence"},
    )
    assert msg_resp.status_code == 201

    sessions_list = client.get("/api/chat/sessions")
    assert sessions_list.status_code == 200
    assert sessions_list.json()["total"] == 1
    assert sessions_list.json()["sessions"][0]["message_count"] == 1

    session_detail = client.get("/api/chat/sessions/demo-1")
    assert session_detail.status_code == 200
    assert len(session_detail.json()["messages"]) == 1


def test_control_router_and_tray_compatibility(tmp_path: Path) -> None:
    db = Mile201DB(tmp_path / "shared.db")
    db.init()
    adapters = AdapterRegistry(
        chat_handler=lambda prompt, sid, backend, mode: {"ok": True, "answer": f"Reply to: {prompt}", "adapter": "test"}
    )
    main_app = create_app(db=db, adapters=adapters)
    ctrl_app = create_control_app(db=db, adapters=adapters)

    main_client = local_client(main_app)
    ctrl_client = local_client(ctrl_app)
    headers = device_headers(main_client)
    main_client.headers.update(headers)
    ctrl_client.headers.update(headers)

    assert ctrl_client.post("/api/mode", json={"mode": "full"}).json()["mode"] == "full"
    assert ctrl_client.post("/api/think", json={"think": False}).json()["think"] is False
    assert ctrl_client.post("/api/fackel", json={"preference": "assistant"}).json()["preference"] == "assistant"
    assert ctrl_client.post("/api/max_tool_rounds", json={"rounds": 8}).json()["max_tool_rounds"] == 8
    assert ctrl_client.post("/api/model", json={"model": "qwen-local"}).json()["model"] == "qwen-local"
    assert ctrl_client.post("/api/backend", json={"name": "ollama"}).json()["backend"] == "ollama"

    slot_res = ctrl_client.post(
        "/api/slots",
        json={"slot_id": "worker_background", "updates": {"enabled": True}},
    )
    assert slot_res.status_code == 200
    assert slot_res.json()["slot"]["enabled"] is True

    chat_res = ctrl_client.post("/api/chat", json={"prompt": "Ping", "chat_id": "tray-1"})
    assert chat_res.status_code == 200
    assert chat_res.json()["answer"] == "Reply to: Ping"

    hist_res = ctrl_client.get("/api/history", params={"chat_id": "tray-1"})
    assert hist_res.status_code == 200
    assert len(hist_res.json()["messages"]) == 2

    # Shared SQLite state is immediately visible via main :8000 app
    main_status = main_client.get("/api/status").json()
    assert main_status["mode"] == "full"
    assert main_status["backend"] == "ollama"
    # The model saved over the separate port has no effect on the chat of the main app.
    assert main_status["model"] == ""
    assert ctrl_client.get("/api/status").json()["model"] == "qwen-local"

    perms_res = main_client.post("/api/permissions", json={"permissions": {"camera": True}})
    assert perms_res.status_code == 200
    assert perms_res.json()["permissions"]["camera"] is True

    talk_res = main_client.post("/api/talk/config", json={"operating_mode": "handsfree"})
    assert talk_res.status_code == 200
    assert talk_res.json()["config"]["operating_mode"] == "handsfree"


@pytest.fixture
def release_dist(tmp_path: Path) -> Path:
    dist_dir = tmp_path / "dist"
    (dist_dir / "tasks").mkdir(parents=True)
    assets = {
        "index.html": b"<html><body>mile201 GUI</body></html>",
        "tasks/index.html": b"<html><body>Tasks Page</body></html>",
    }
    for path, data in assets.items():
        (dist_dir / path).write_bytes(data)
    (dist_dir / "dist-manifest.json").write_text(
        json.dumps({
            "schema": "ellmos-system-gui.dist.v1",
            "source_commit": "a" * 40,
            "files": {path: sha256(data).hexdigest() for path, data in assets.items()},
        }),
        encoding="utf-8",
    )
    return dist_dir


def test_static_gui_serving_and_path_traversal_guard(tmp_path: Path, release_dist: Path) -> None:
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("do-not-expose", encoding="utf-8")

    app = create_app(db_path=tmp_path / "mile201.db", gui_dist_dir=release_dist)
    client = local_client(app)

    root = client.get("/")
    assert root.status_code == 200
    assert "mile201 GUI" in root.text

    sub = client.get("/tasks")
    assert sub.status_code == 200
    assert "Tasks Page" in sub.text

    daemon = client.get("/daemon", follow_redirects=False)
    assert (daemon.status_code, daemon.headers["location"]) == (307, "/routinen")

    assert client.get("/api/gui/capabilities").status_code == 401
    caps = client.get("/api/gui/capabilities", headers=device_headers(client)).json()
    assert caps["gui"]["status"] == "installed"
    assert caps["gui"]["files_verified"] == 2
    assert caps["gui"]["integrity_verified"] is True
    assert caps["gui"]["release_pin_verified"] is None
    assert caps["gui"]["source_commit"] == "a" * 40
    assert client.get("/dist-manifest.json").content == (release_dist / "dist-manifest.json").read_bytes()

    # Path traversal blocked
    traversal = client.get("/../secret.txt")
    assert traversal.status_code == 404
    encoded_traversal = client.get("/%2e%2e/secret.txt")
    assert encoded_traversal.status_code == 404


@pytest.mark.parametrize(("damage", "reason"), [
    ("modified", "gui_dist_asset_hash_mismatch"),
    ("missing", "gui_dist_file_set_mismatch"),
    ("undeclared", "gui_dist_file_set_mismatch"),
    ("missing_manifest", "gui_dist_manifest_missing"),
    ("invalid_manifest", "gui_dist_manifest_invalid"),
    ("duplicate_manifest_key", "gui_dist_manifest_invalid"),
])
def test_configured_gui_must_pass_manifest_verification(
    tmp_path: Path, release_dist: Path, damage: str, reason: str,
) -> None:
    asset = release_dist / "tasks/index.html"
    manifest = release_dist / "dist-manifest.json"
    if damage == "modified":
        asset.write_bytes(b"edited")
    elif damage == "missing":
        asset.unlink()
    elif damage == "undeclared":
        (release_dist / "undeclared.js").write_bytes(b"// unlisted")
    elif damage == "missing_manifest":
        manifest.unlink()
    elif damage == "invalid_manifest":
        manifest.write_text('{"schema":"wrong","files":{}}', encoding="utf-8")
    else:
        original = manifest.read_text(encoding="utf-8")
        manifest.write_text(original.replace('"index.html":', '"index.html":"old","index.html":'), encoding="utf-8")
    database = tmp_path / "mile201.db"
    with pytest.raises(GuiDistError, match=reason):
        create_app(db_path=database, gui_dist_dir=release_dist)
    assert not database.exists()


def test_gui_serves_only_startup_verified_bytes(tmp_path: Path, release_dist: Path) -> None:
    app = create_app(db_path=tmp_path / "mile201.db", gui_dist_dir=release_dist)
    client = local_client(app)
    old_index = client.get("/").content
    old_task = client.get("/tasks").content
    old_manifest = client.get("/dist-manifest.json").content
    (release_dist / "index.html").write_bytes(b"changed")
    (release_dist / "tasks/index.html").unlink()
    (release_dist / "dist-manifest.json").write_bytes(b"changed manifest")
    (release_dist / "undeclared.js").write_bytes(b"// unlisted")

    assert client.get("/").content == old_index
    assert client.get("/tasks").content == old_task
    assert client.get("/dist-manifest.json").content == old_manifest
    assert client.get("/undeclared.js").status_code == 404


def test_gui_accepts_external_manifest_pin_from_environment(
    tmp_path: Path, release_dist: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = release_dist / "dist-manifest.json"
    monkeypatch.setenv("MILE201_GUI_DIST", str(release_dist))
    monkeypatch.setenv("MILE201_GUI_MANIFEST_SHA256", sha256(manifest.read_bytes()).hexdigest().upper())
    with local_client(create_app(db_path=tmp_path / "mile201.db")) as client:
        assert client.get("/").status_code == 200
        headers = device_headers(client)
        caps = client.get("/api/gui/capabilities", headers=headers).json()
        assert caps["gui"]["integrity_verified"] is True
        assert caps["gui"]["release_pin_verified"] is True
        assert caps["kit"]["release_pin_verified"] is True
        assert client.get("/api/status", headers=headers).json()["gui"]["release_pin_verified"] is True


def test_gui_pin_rejects_replaced_manifest_even_if_assets_match(
    tmp_path: Path, release_dist: Path,
) -> None:
    manifest = release_dist / "dist-manifest.json"
    expected = sha256(manifest.read_bytes()).hexdigest()
    modified = b"edited payload"
    record = json.loads(manifest.read_bytes())
    record["files"]["index.html"] = sha256(modified).hexdigest()
    (release_dist / "index.html").write_bytes(modified)
    manifest.write_text(json.dumps(record), encoding="utf-8")
    db_file = tmp_path / "mile201.db"
    with pytest.raises(GuiDistError, match="gui_dist_manifest_pin_mismatch"):
        create_app(db_path=db_file, gui_dist_dir=release_dist, gui_manifest_sha256=expected)
    assert not db_file.exists()


@pytest.mark.parametrize("invalid", ["", "a" * 63, "g" * 64, "sha256:" + "a" * 64])
def test_gui_rejects_malformed_pin(tmp_path: Path, release_dist: Path, invalid: str) -> None:
    db_file = tmp_path / "mile201.db"
    with pytest.raises(GuiDistError, match="gui_dist_manifest_pin_invalid"):
        create_app(db_path=db_file, gui_dist_dir=release_dist, gui_manifest_sha256=invalid)
    assert not db_file.exists()


def test_gui_rejects_linked_asset_even_when_target_bytes_match(tmp_path: Path, release_dist: Path) -> None:
    index = release_dist / "index.html"
    outside = tmp_path / "outside.html"
    outside.write_bytes(index.read_bytes())
    index.unlink()
    try:
        index.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    with pytest.raises(GuiDistError, match="gui_dist_path_invalid"):
        create_app(db_path=tmp_path / "mile201.db", gui_dist_dir=release_dist)


def test_bearer_auth_protects_mutations(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "mile201.db", auth_token="secret-token-201", device_auth=False)
    client = local_client(app)

    assert client.get("/health").status_code == 200
    assert client.get("/api/tasks").status_code == 401
    assert client.post("/api/tasks", json={"title": "Blocked"}).status_code == 401
    assert client.post(
        "/api/tasks",
        json={"title": "Allowed"},
        headers={"Authorization": "Bearer wrong-token"},
    ).status_code == 401

    allowed = client.post(
        "/api/tasks",
        json={"title": "Allowed"},
        headers={"Authorization": "Bearer secret-token-201"},
    )
    assert allowed.status_code == 201


@pytest.mark.parametrize("prompt", ["", " \t\n", "\u2003"])
def test_blank_prompt_has_field_error_and_writes_no_session(tmp_path: Path, prompt: str) -> None:
    db = Mile201DB(tmp_path / "shared.db")
    token = "synthetic-token"
    with local_client(create_control_app(db=db, auth_token=token, device_auth=False)) as control:
        response = control.post(
            "/api/chat", headers={"Authorization": f"Bearer {token}"},
            json={"prompt": prompt, "chat_id": "blank"},
        )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "prompt"]
    assert db.get_session("blank") is None


def test_chat_uses_canonical_session_id_on_both_listeners(tmp_path: Path) -> None:
    db = Mile201DB(tmp_path / "shared.db")
    adapters = AdapterRegistry(
        specs=(),
        chat_handler=lambda prompt, sid, backend, mode: {"answer": f"Reply for {sid}"},
    )
    token = "synthetic-token"
    headers = {"Authorization": f"Bearer {token}"}

    with (
        local_client(create_app(db=db, auth_token=token, device_auth=False, adapters=adapters)) as main,
        local_client(create_control_app(db=db, auth_token=token, device_auth=False, adapters=adapters)) as control,
    ):
        for client, payload, expected_id in (
            (control, {"chat_id": "  session-1  "}, "session-1"),
            (main, {"chat_id": "session-1"}, "session-1"),
            (main, {"chat_id": " session-1 "}, "session-1"),
            (control, {}, "tray-prompt"),
        ):
            prompt = "  Synthetic message  "
            response = client.post("/api/chat", headers=headers, json={"prompt": prompt, **payload})
            assert response.status_code == 200
            turn = response.json()
            assert turn["chat_id"] == expected_id
            assert turn["user_message"]["session_id"] == expected_id
            assert turn["user_message"]["content"] == prompt
            assert turn["assistant_message"]["session_id"] == expected_id
            assert turn["answer"] == f"Reply for {expected_id}"

    assert {session["id"]: session["message_count"] for session in db.list_sessions()} == {
        "session-1": 6,
        "tray-prompt": 2,
    }


@pytest.mark.parametrize("existing", [False, True])
def test_parallel_chat_turns_share_one_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool,
) -> None:
    db_path = tmp_path / "shared.db"
    session_id = "shared-session"
    missing_lookup = Barrier(2)
    original_get_session = Mile201DB.get_session

    def synchronize_standalone_lookup(db: Mile201DB, lookup_id: str):
        session = original_get_session(db, lookup_id)
        if lookup_id == session_id and session is None:
            # The former get-then-create path let both callers see an absent row.
            missing_lookup.wait(timeout=5)
        return session

    monkeypatch.setattr(Mile201DB, "get_session", synchronize_standalone_lookup)
    adapters = AdapterRegistry(
        specs=(),
        chat_handler=lambda prompt, sid, backend, mode: {"answer": f"Reply to {prompt}"},
    )
    token = "synthetic-token"
    headers = {"Authorization": f"Bearer {token}"}
    start = Barrier(2)

    def send_turn(client: TestClient, chat_id: str, prompt: str):
        start.wait(timeout=5)
        return client.post("/api/chat", headers=headers, json={"chat_id": chat_id, "prompt": prompt})

    with (
        local_client(
            create_app(db_path=db_path, auth_token=token, device_auth=False, adapters=adapters), raise_server_exceptions=False,
        ) as main,
        local_client(
            create_control_app(db_path=db_path, auth_token=token, device_auth=False, adapters=adapters),
            raise_server_exceptions=False,
        ) as control,
    ):
        if existing:
            created = main.post(
                "/api/chat/sessions",
                headers=headers,
                json={"id": session_id, "title": "Original title", "metadata": {"source": "fixture"}},
            )
            assert created.status_code == 201

        with ThreadPoolExecutor(max_workers=2) as pool:
            main_turn = pool.submit(send_turn, main, session_id, "Main message")
            control_turn = pool.submit(send_turn, control, f" {session_id} ", "Control message")
            responses = [main_turn.result(timeout=10), control_turn.result(timeout=10)]

        expected_messages = {}
        for response, prompt in zip(responses, ["Main message", "Control message"]):
            assert response.status_code == 200, response.text
            turn = response.json()
            assert turn["chat_id"] == session_id
            assert turn["answer"] == f"Reply to {prompt}"
            for role, message in (("user", prompt), ("assistant", turn["answer"])):
                entry = turn[f"{role}_message"]
                assert entry["session_id"] == session_id
                assert entry["role"] == role
                assert entry["content"] == message
                expected_messages[entry["id"]] = entry

        sessions = main.get("/api/chat/sessions", headers=headers).json()["sessions"]
        assert [(session["id"], session["message_count"]) for session in sessions] == [(session_id, 4)]
        if existing:
            assert sessions[0]["title"] == "Original title"
            assert sessions[0]["metadata"] == {"source": "fixture"}
        history = control.get("/api/history", headers=headers, params={"chat_id": session_id}).json()["messages"]
        assert {entry["id"]: entry for entry in history} == expected_messages

        duplicate = main.post("/api/chat/sessions", headers=headers, json={"id": f" {session_id} "})
        assert duplicate.status_code == 409


@pytest.mark.parametrize("chat_id", [None, "", " \t\u2003 ", 7, "x" * 121])
def test_invalid_chat_id_is_rejected_before_chat_actions(tmp_path: Path, chat_id: str | int | None) -> None:
    db = Mile201DB(tmp_path / "shared.db")
    handled_session_ids: list[str] = []

    def handle_chat(prompt: str, session_id: str, backend: str, mode: str) -> dict[str, str]:
        handled_session_ids.append(session_id)
        return {"answer": "Synthetic reply"}

    adapters = AdapterRegistry(specs=(), chat_handler=handle_chat)
    token = "synthetic-token"
    with local_client(create_control_app(db=db, auth_token=token, device_auth=False, adapters=adapters)) as control:
        response = control.post(
            "/api/chat",
            headers={"Authorization": f"Bearer {token}"},
            json={"prompt": "Synthetic message", "chat_id": chat_id},
        )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "chat_id"]
    assert db.list_sessions() == []
    assert handled_session_ids == []


def test_legacy_modules_keep_sorted_rows_and_empty_missing_package_names(tmp_path: Path) -> None:
    db = Mile201DB(tmp_path / "legacy-modules.db")
    registry = AdapterRegistry()
    for spec in registry.specs:
        registry.register_probe(
            spec.module_id,
            lambda item: AdapterStatus(
                module_id=item.module_id,
                role=item.role,
                repo_url=item.repo_url,
                available=False,
                state="unavailable",
                reason="optional_module_not_installed",
            ),
        )

    app = create_app(db=db, adapters=registry, auth_token="test-token", device_auth=False)
    client = local_client(app)
    client.headers.update({"Authorization": "Bearer test-token"})
    payload = client.get("/api/modules").json()

    expected_ids = sorted(spec.module_id for spec in registry.specs)
    assert [module["id"] for module in payload["modules"]] == expected_ids
    assert all(module["package_name"] == "" for module in payload["modules"])
    count = len(PUBLIC_ADAPTER_SPECS)
    assert payload["summary"] == {"total": count, "available": 0, "unavailable": count}
    assert payload["composition"]["state"] == "not_configured"


def test_create_app_passes_gui_dist_to_default_adapter_registry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(app_module, "verify_gui_dist", lambda _root, **_kwargs: None)

    app = create_app(
        db_path=tmp_path / "gui-dist.db",
        gui_dist_dir=tmp_path,
        auth_token="test-token",
        device_auth=False,
    )

    assert app.state.adapters._gui_dist_dir == tmp_path


def test_marker_modules_api_reports_required_status_and_filters_stale_non_profile_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))
    db = Mile201DB(tmp_path / "marker.db")
    registry = AdapterRegistry(profile="marker")

    for spec in registry.specs:
        available = spec.requirement == "required"
        registry.register_probe(
            spec.module_id,
            lambda item, installed=available: AdapterStatus(
                module_id=item.module_id,
                role=item.role,
                repo_url=item.repo_url,
                available=installed,
                state="available" if installed else "unavailable",
                package_name=item.dist_candidates[0] if item.dist_candidates else item.module_id,
                import_name=item.import_candidates[0] if item.import_candidates else "",
                reason=None if installed else "optional_module_not_installed",
            ),
        )

    app = create_app(db=db, adapters=registry, auth_token="test-token", device_auth=False)
    db.upsert_module(
        module_id="ticket-master",
        kind="adapter",
        enabled=False,
        status="unavailable",
        detail={"reason": "optional_module_not_installed"},
    )
    client = local_client(app)
    client.headers.update({"Authorization": "Bearer test-token"})
    response = client.get("/api/modules")

    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["total"] == 13
    assert len(payload["modules"]) == 13
    assert "ticket-master" not in {module["id"] for module in payload["modules"]}
    assert all(module["required"] is True for module in payload["modules"])
    assert all(module["available"] is True for module in payload["modules"])
    assert payload["composition"] == {
        "profile": "marker",
        "state": "ready",
        "all_required_available": True,
        "missing_required": [],
        "reason": None,
    }
    gui_capabilities = client.get("/api/gui/capabilities").json()
    assert "ticket-master" not in gui_capabilities["modules"]
    assert "ticket-master" not in gui_capabilities["missing_adapters"]

    status_payload = client.get("/api/status").json()
    assert status_payload["counts"]["modules"] == 13
    assert status_payload["adapters"] == {"total": 13, "available": 13, "unavailable": 0}

    db.upsert_module(
        module_id="ocean-resources",
        kind="adapter",
        enabled=False,
        status="unavailable",
        detail={"required": True, "profile": "marker", "reason": "requires_python_3_11"},
    )
    unavailable = client.get("/api/modules").json()
    ocean = next(module for module in unavailable["modules"] if module["id"] == "ocean-resources")
    assert ocean["available"] is False
    assert ocean["reason"] == "requires_python_3_11"
    assert unavailable["composition"]["all_required_available"] is False
    assert unavailable["composition"]["missing_required"] == ["ocean-resources"]


def test_status_without_profile_counts_only_legacy_modules(tmp_path: Path) -> None:
    db = Mile201DB(tmp_path / "legacy-counts.db")
    db.init()
    registry = AdapterRegistry()
    for spec in registry.specs:
        db.upsert_module(
            module_id=spec.module_id,
            kind="adapter",
            enabled=False,
            status="unavailable",
            detail={"profile": None},
        )
    for module_id in ("marker-extra-1", "marker-extra-2", "marker-extra-3", "marker-extra-4", "marker-extra-5", "marker-extra-6"):
        db.upsert_module(
            module_id=module_id,
            kind="adapter",
            enabled=False,
            status="unavailable",
            detail={"profile": "marker"},
        )

    client = local_client(create_app(db=db, adapters=registry, auth_token="test-token", device_auth=False))
    client.headers.update({"Authorization": "Bearer test-token"})

    payload = client.get("/api/status").json()

    assert payload["counts"]["modules"] == payload["adapters"]["total"] == len(PUBLIC_ADAPTER_SPECS)


def test_marker_modules_api_includes_optional_module_only_when_installed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))
    db = Mile201DB(tmp_path / "marker-optional.db")
    registry = AdapterRegistry(profile="marker")
    for spec in registry.specs:
        installed = True
        registry.register_probe(
            spec.module_id,
            lambda item, available=installed: AdapterStatus(
                module_id=item.module_id,
                role=item.role,
                repo_url=item.repo_url,
                available=available,
                state="available" if available else "unavailable",
                package_name=item.dist_candidates[0] if item.dist_candidates else item.module_id,
                import_name=item.import_candidates[0] if item.import_candidates else "",
                reason=None if available else "optional_module_not_installed",
            ),
        )
    client = local_client(create_app(db=db, adapters=registry, auth_token="test-token", device_auth=False))
    client.headers.update({"Authorization": "Bearer test-token"})
    payload = client.get("/api/modules").json()
    modules = {module["id"]: module for module in payload["modules"]}
    assert len(modules) == 18
    optional_ids = {spec.module_id for spec in registry.specs if spec.requirement == "optional"}
    assert optional_ids == {
        f"{adapters_module._LEGACY_NAMESPACE}-talk", f"{adapters_module._LEGACY_NAMESPACE}-tray",
        "llm-note", "clutch", "agents-heart",
    }
    for module_id in optional_ids:
        assert modules[module_id]["required"] is False
        assert modules[module_id]["available"] is True
        assert modules[module_id]["source_commit"] is None
    assert payload["composition"]["all_required_available"] is True

def test_marker_reports_the_launched_release_and_rechecks_files(tmp_path, release_dist):
    registry = AdapterRegistry(profile="marker", gui_dist_dir=release_dist)
    gui = f"{adapters_module._LEGACY_NAMESPACE}-system-gui"
    original = next(s for s in registry.specs if s.module_id == gui)
    manifest_path = release_dist / "dist-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["version"] = "0.9.4"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    digest = sha256(manifest_path.read_bytes()).hexdigest()
    app = create_app(workspace=tmp_path, gui_dist_dir=release_dist, gui_manifest_sha256=digest, adapters=registry)
    with local_client(app) as client:
        client.headers.update(device_headers(client))
        modules = client.get("/api/modules").json()["modules"]
        web = next(m for m in modules if m["id"] == gui)
        assert web["available"] and web["source_commit"] == "a" * 40 and web["version"] == "0.9.4"
        assert web["installation_kind"] == "gui_archive" and web["readme_languages"] == []
        assert not next(m for m in modules if m["id"] == "mile201")["source_commit"]
        assert registry.probe_one(gui).available
        # A self-consistent replacement is still not the release passed at launch.
        manifest["source_commit"] = "b" * 40
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        assert registry.probe_one(gui).reason == "gui_dist_manifest_pin_mismatch"
        manifest["source_commit"] = "a" * 40
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        (release_dist / "index.html").write_bytes(b"edited")
        assert not registry.probe_one(gui).available
    assert next(s for s in AdapterRegistry(profile="marker").specs if s.module_id == gui) == original


def test_marker_does_not_promote_unpinned_or_unrelated_gui(tmp_path, release_dist, monkeypatch):
    monkeypatch.delenv("MILE201_GUI_MANIFEST_SHA256", raising=False)
    gui = f"{adapters_module._LEGACY_NAMESPACE}-system-gui"
    registry = AdapterRegistry(profile="marker", gui_dist_dir=release_dist)
    create_app(workspace=tmp_path, gui_dist_dir=release_dist, adapters=registry)
    assert registry.probe_one(gui).reason == "gui_dist_manifest_pin_mismatch"
    spec = next(s for s in registry.specs if s.module_id == gui)
    custom = AdapterRegistry(specs=(spec,), profile="marker", gui_dist_dir=release_dist)
    digest = sha256((release_dist / "dist-manifest.json").read_bytes()).hexdigest()
    create_app(workspace=tmp_path, gui_dist_dir=release_dist, gui_manifest_sha256=digest, adapters=custom)
    assert custom.probe_one(gui).reason == "gui_dist_manifest_pin_mismatch"


def test_marker_reports_only_checked_installed_provider_bindings(tmp_path):
    from mile201.roles import INSTALL_SCHEMA, MODULE_MANIFEST, REPORT_SCHEMA

    def provider(name, revision, repository):
        return {"ref": f"module:{name}", "kind": "module", "status": "resolved", "detail": {"binding": {
            "catalog_id": name, "placement_id": name, "commit": revision, "repository": repository,
            "provider_manifest": MODULE_MANIFEST, "provider_verified": True,
            "verification": {"provider_id": name, "head": revision, "repository": repository},
        }}}

    core = provider("mile201", "d" * 40, "https://github.com/open201miles/mile201")
    usmc = provider("USMC", "c" * 40, "https://github.com/open201miles/usmc.git")
    fake = provider("lock-master", "f" * 40, "https://github.com/elsewhere/lock-master")
    stale = provider("assistant-core", "b" * 40, "https://github.com/open201miles/assistant-core")
    stale["detail"]["binding"]["verification"]["head"] = "e" * 40
    items = [core, usmc, fake, stale]
    receipt = {"schema": INSTALL_SCHEMA, "workspace": str(tmp_path.resolve()), "plan": {
        "transaction": {"schema": REPORT_SCHEMA, "apply": True, "components": items}}}

    def sources():
        (tmp_path / "ocean.install.json").write_text(json.dumps(receipt), encoding="utf-8")
        app = create_app(workspace=tmp_path, adapters=AdapterRegistry(profile="marker"))
        with local_client(app) as client:
            response = client.get("/api/modules", headers=device_headers(client))
            assert response.status_code == 200
            return {row["id"]: row["source_commit"] for row in response.json()["modules"] if row["source_commit"]}

    assert sources() == {"mile201": "d" * 40, "USMC": "c" * 40}
    items.append(core)
    assert sources() == {}
    items.pop()
    receipt["workspace"] = str(tmp_path / "other")
    assert sources() == {}

def test_verified_release_without_a_version_never_inherits_a_stale_label(tmp_path, release_dist, monkeypatch):
    manifest = release_dist / "dist-manifest.json"
    monkeypatch.setenv("MILE201_GUI_MANIFEST_SHA256", sha256(manifest.read_bytes()).hexdigest())
    registry = AdapterRegistry(profile="marker", gui_dist_dir=release_dist)
    create_app(workspace=tmp_path, gui_dist_dir=release_dist, adapters=registry)
    web = next(s for s in registry.specs if s.module_kind == "web_bundle")
    assert web.source_commit == "a" * 40 and web.version == ""
    assert registry.probe_one(web.module_id).available
