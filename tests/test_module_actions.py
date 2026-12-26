import json
import subprocess
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_app import device_headers, local_client

from mile201 import module_actions
from mile201.app import create_app

ORIGIN = "http://127.0.0.1:8000"
CATALOG_ID = "lock-master"
PIN = "a" * 40
CATALOG_URL = "/api/modules/catalog"


@pytest.fixture
def installer_config(tmp_path, monkeypatch):
    installer = tmp_path / "installer" / "ocean.py"
    installer.parent.mkdir()
    installer.touch()
    bundles = tmp_path / "bundles"
    marker = bundles / "marker"
    marker.mkdir(parents=True)
    for name in ("system.v1.json", "modules.catalog.json", "component-bindings.json"):
        (marker / name).touch()
    architecture = installer.parent / "architecture"
    architecture.mkdir()
    (architecture / "marker.source-pins.v1.json").touch()
    skills_registry = tmp_path / "skills" / "registry" / "components.json"
    skills_registry.parent.mkdir(parents=True)
    skills_registry.touch()
    config = tmp_path / "installer.json"
    config.write_text(json.dumps({
        "installer": str(installer),
        "bundles_root": str(bundles),
        "skills_registry": str(skills_registry),
    }), encoding="utf-8")
    monkeypatch.setenv(module_actions.CONFIG_ENV, str(config))
    return config


@pytest.fixture
def api(tmp_path, monkeypatch, installer_config):
    installer = tmp_path / "installer" / "ocean.py"
    bundles = tmp_path / "bundles"
    # Exercise the same state-directory inference used by mile201 serve.
    app = create_app(db_path=tmp_path / "state" / "mile201.db")
    calls = []
    installer_state = {"pin": PIN, "exit": 0}
    refreshes = []
    original_sync = app.state.adapters.sync_to_db

    def sync(store):
        refreshes.append(store)
        return original_sync(store)

    def report_for(args, options):
        calls.append(args)
        assert args[1:3] == [str(installer), "module"]
        if args[3] == "list":
            assert args[4] == "--workspace"
        for option, path in (
            ("--workspace", tmp_path),
            ("--bundles-root", bundles),
            ("--system-manifest", bundles / "marker" / "system.v1.json"),
            ("--modules-catalog", bundles / "marker" / "modules.catalog.json"),
            ("--component-bindings", bundles / "marker" / "component-bindings.json"),
            ("--source-pins", installer.parent / "architecture" / "marker.source-pins.v1.json"),
            ("--skills-registry", tmp_path / "skills" / "registry" / "components.json"),
        ):
            assert args[args.index(option) + 1] == str(path)
        assert "--json" in args
        assert options["cwd"] == installer.parent
        assert options["stdin"] == subprocess.DEVNULL
        assert options["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert not options.get("shell")
        if args[3] == "list":
            return installer_state["catalog"], installer_state.get("catalog_exit", 0)
        apply = "--apply" in args
        code = installer_state["exit"] if apply else installer_state.get("preview_exit", 0)
        report = {
            "schema": "installer.open-ocean.module-command.v1",
            "action": args[3], "module": {"id": args[4]},
            "pin": {"kind": "git-commit", "value": installer_state["pin"]},
            "result": "failed" if code else installer_state.get("preview_result", "planned"),
            "target": str(tmp_path / "modules" / args[4]),
            "receipt_path": str(tmp_path / ".ocean-module-receipts" / f"{args[4]}.json"),
        }
        if apply and code == 0:
            report["result"] = "installed" if args[3] == "install" else "removed"
            if "omit" in installer_state:
                del report[installer_state["omit"]]
        if code == 10:
            report.update(expected_commit=args[args.index("--expect-commit") + 1], actual_commit=installer_state["pin"])
        return report, code

    def run(args, **options):
        assert "--apply" not in args and "--expect-commit" not in args
        assert options["timeout"] == module_actions.INSTALLER_TIMEOUT
        report, code = report_for(args, options)
        if args[3] == "list" and installer_state.get("catalog_timeout"):
            raise subprocess.TimeoutExpired(args, options["timeout"])
        return subprocess.CompletedProcess(args, code, json.dumps(report), installer_state.get("catalog_stderr", ""))

    def popen(args, **options):
        assert "--apply" in args
        report, code = report_for(args, options)
        process = Mock()

        def wait(*, timeout):
            assert timeout == module_actions.INSTALLER_TIMEOUT
            if installer_state.get("timeout"):
                raise subprocess.TimeoutExpired(args, timeout)
            options["stdout"].write(json.dumps(report).encode("utf-8"))
            return code

        process.wait.side_effect = wait
        installer_state["process"] = process
        return process

    monkeypatch.setattr(app.state.adapters, "sync_to_db", sync)
    monkeypatch.setattr(module_actions.subprocess, "run", run)
    monkeypatch.setattr(module_actions.subprocess, "Popen", popen)
    with local_client(app) as client:
        headers = {**device_headers(client), "Origin": ORIGIN}
        yield client, headers, calls, installer_state, refreshes


def _preview(client, headers, action="install"):
    response = client.post(f"/api/modules/{action}/preview", headers=headers, json={"catalog_id": CATALOG_ID})
    assert response.status_code == 200
    return {"catalog_id": CATALOG_ID, "preview_token": response.json()["preview_token"]}


@pytest.mark.parametrize("action", ["install", "remove"])
def test_preview_apply_and_replay(api, action):
    client, headers, calls, _, refreshes = api
    caps = client.get("/api/gui/capabilities", headers=headers).json()["endpoints"]
    for step in ("preview", "apply"):
        row = next(row for row in caps if row["path"] == f"/api/modules/{action}/{step}")
        assert row["available"] and row["auth"] == "device-bearer"
    payload = _preview(client, headers, action)
    assert len(calls) == 1 and "--apply" not in calls[0]
    assert not refreshes
    path = f"/api/modules/{action}/apply"
    response = client.post(path, headers=headers, json=payload)
    assert response.status_code == 200 and response.json()["action"] == action
    assert len(calls) == 2 and calls[1][-3:] == ["--apply", "--expect-commit", PIN]
    assert refreshes == [client.app.state.db]
    assert client.post(path, headers=headers, json=payload).status_code == 409
    assert len(calls) == 2 and len(refreshes) == 1


@pytest.mark.parametrize("action", ["remove", "install"], ids=["absent", "already-installed"])
def test_noop_preview_does_not_store_token(api, monkeypatch, action):
    client, headers, calls, state, refreshes = api
    state["preview_result"] = "noop"
    token_factory = Mock(return_value="a" * 43)
    monkeypatch.setattr(module_actions.secrets, "token_urlsafe", token_factory)
    body = {"catalog_id": CATALOG_ID}

    response = client.post(f"/api/modules/{action}/preview", headers=headers, json=body)

    assert response.status_code == 200
    report = response.json()
    assert report["result"] == "noop"
    assert report["pin"] == {"kind": "git-commit", "value": PIN}
    assert "preview_token" not in report
    token_factory.assert_not_called()
    response = client.post(
        f"/api/modules/{action}/apply", headers=headers,
        json={**body, "preview_token": token_factory.return_value},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "module_preview_invalid_or_expired"
    assert len(calls) == 1 and not refreshes


@pytest.mark.parametrize("step", ["preview", "apply"])
def test_auth_loopback_and_origin(api, step):
    client, headers, calls, _, _ = api
    url = f"/api/modules/install/{step}"
    body = {"catalog_id": CATALOG_ID}
    if step == "apply":
        body["preview_token"] = "a" * 43
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, json=body, headers={**headers, "Authorization": "Bearer m201d_" + "a" * 43}).status_code == 401
    assert client.post(url, json=body, headers={"Authorization": headers["Authorization"]}).status_code == 403
    assert client.post(url, json=body, headers={**headers, "Origin": "http://example.test"}).status_code == 403
    assert client.post(url, json=body, headers={**headers, "Host": "example.test"}).status_code == 403
    with TestClient(client.app, base_url=ORIGIN, client=("192.0.2.10", 1234)) as remote:
        assert remote.post(url, json=body, headers=headers).status_code == 403
    assert not calls


@pytest.mark.parametrize("catalog_id", ["../x", "a\\b", "https://example.test", "--apply", "CON.txt", "", 4])
def test_rejects_unsafe_ids(api, catalog_id):
    client, headers, calls, _, _ = api
    response = client.post("/api/modules/install/preview", headers=headers, json={"catalog_id": catalog_id})
    assert response.status_code == 422
    assert not calls


def test_confirmation_binding_and_expiry(api, monkeypatch):
    client, headers, calls, _, _ = api
    payload = _preview(client, headers)
    path = "/api/modules/install/apply"
    other_device = {**device_headers(client), "Origin": ORIGIN}
    assert client.post(path, json=payload, headers=other_device).status_code == 409
    assert client.post(path, json={**payload, "catalog_id": "other"}, headers=headers).status_code == 409
    assert client.post("/api/modules/remove/apply", json=payload, headers=headers).status_code == 409
    expiry = module_actions.time.monotonic() + module_actions.PREVIEW_TTL
    monkeypatch.setattr(module_actions, "time", type("Clock", (), {"monotonic": staticmethod(lambda: expiry)}))
    assert client.post(path, json=payload, headers=headers).status_code == 409
    assert len(calls) == 1


@pytest.mark.parametrize("action", ["install", "remove"])
def test_new_placement_guard_invalidates_preview_without_disclosing_paths(api, action):
    client, headers, calls, state, refreshes = api
    base = f"/api/modules/{action}"
    payload = _preview(client, headers, action)
    state["exit"] = 7
    changed = client.post(base + "/apply", json=payload, headers=headers)
    assert changed.status_code == 409 and changed.json()["detail"] == "module_placement_protected"
    replay = client.post(base + "/apply", json=payload, headers=headers)
    assert replay.status_code == 409 and replay.json()["detail"] == "module_preview_invalid_or_expired"
    assert len(calls) == 2 and not refreshes
    state["preview_exit"] = 7
    denied = client.post(base + "/preview", json={"catalog_id": CATALOG_ID}, headers=headers)
    assert denied.status_code == 422 and denied.json()["detail"] == "module_placement_protected"
    assert len(calls) == 3 and not refreshes


def test_pin_changed_before_apply(api):
    client, headers, calls, state, refreshes = api
    payload = _preview(client, headers)
    state["pin"] = "b" * 40
    state["exit"] = 10
    response = client.post("/api/modules/install/apply", json=payload, headers=headers)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["result"] == "failed"
    assert detail["expected_commit"] == PIN and detail["actual_commit"] == state["pin"]
    assert len(calls) == 2 and calls[1][-3:] == ["--apply", "--expect-commit", PIN]
    assert not refreshes


def test_apply_timeout_leaves_installer_running(api):
    client, headers, _, state, refreshes = api
    payload = _preview(client, headers)
    state["timeout"] = True
    response = client.post("/api/modules/install/apply", json=payload, headers=headers)
    assert response.status_code == 504
    detail = response.json()["detail"]
    assert "operation continues" in detail["message"]
    assert detail["refresh_endpoint"] == "/api/modules/refresh"
    state["process"].wait.assert_called_once_with(timeout=module_actions.INSTALLER_TIMEOUT)
    state["process"].kill.assert_not_called()
    state["process"].terminate.assert_not_called()
    assert not refreshes


@pytest.mark.parametrize("field", ["result", "pin", "receipt_path"])
def test_incomplete_apply_receipt_does_not_refresh(api, field):
    client, headers, _, state, refreshes = api
    payload = _preview(client, headers)
    state["omit"] = field
    response = client.post("/api/modules/install/apply", json=payload, headers=headers)
    assert response.status_code == 500
    assert response.json()["detail"] == "module_installer_response_invalid"
    assert not refreshes


@pytest.mark.parametrize(("exit_code", "http_status"), [(2, 400), (3, 422), (6, 423)])
def test_preview_errors(api, exit_code, http_status):
    client, headers, calls, state, refreshes = api
    state["preview_exit"] = exit_code
    response = client.post("/api/modules/install/preview", json={"catalog_id": CATALOG_ID}, headers=headers)
    assert response.status_code == http_status and response.json()["detail"]["result"] == "failed"
    assert len(calls) == 1 and "--apply" not in calls[0] and not refreshes


@pytest.mark.parametrize(("exit_code", "http_status"), [(4, 500), (6, 423)])
def test_apply_error_consumes_token_without_refresh(api, exit_code, http_status):
    client, headers, calls, state, refreshes = api
    payload = _preview(client, headers)
    state["exit"] = exit_code
    path = "/api/modules/install/apply"
    response = client.post(path, json=payload, headers=headers)
    assert response.status_code == http_status and response.json()["detail"]["result"] == "failed"
    assert client.post(path, json=payload, headers=headers).status_code == 409
    assert len(calls) == 2 and not refreshes


def test_missing_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv(module_actions.CONFIG_ENV, raising=False)
    with local_client(create_app(workspace=tmp_path)) as client:
        headers = {**device_headers(client), "Origin": ORIGIN}
        response = client.post("/api/modules/install/preview", json={"catalog_id": CATALOG_ID}, headers=headers)
        assert response.status_code == 503
        assert module_actions.CONFIG_ENV in response.json()["detail"]
        response = client.get(CATALOG_URL, headers=headers)
        assert response.status_code == 503
        assert module_actions.CONFIG_ENV in response.json()["detail"]
        endpoints = client.get("/api/gui/capabilities", headers=headers).json()["endpoints"]
        assert next(row for row in endpoints if row["path"] == CATALOG_URL)["available"] is False


@pytest.mark.parametrize("missing", [
    "skills_registry",
    "skills/registry/components.json",
    "bundles/marker/component-bindings.json",
    "installer/architecture/marker.source-pins.v1.json",
])
def test_missing_marker_input_returns_invalid_config(tmp_path, installer_config, missing):
    if missing == "skills_registry":
        config = json.loads(installer_config.read_text(encoding="utf-8"))
        del config["skills_registry"]
        installer_config.write_text(json.dumps(config), encoding="utf-8")
    else:
        (tmp_path / missing).unlink()
    with local_client(create_app(workspace=tmp_path)) as client:
        headers = {**device_headers(client), "Origin": ORIGIN}
        for action in ("install", "remove"):
            for step in ("preview", "apply"):
                body = {"catalog_id": CATALOG_ID}
                if step == "apply":
                    body["preview_token"] = "a" * 43
                response = client.post(f"/api/modules/{action}/{step}", json=body, headers=headers)
                assert response.status_code == 503
                assert response.json()["detail"].startswith(f"Invalid {module_actions.CONFIG_ENV}:")
        response = client.get(CATALOG_URL, headers=headers)
        assert response.status_code == 503
        assert response.json()["detail"].startswith(f"Invalid {module_actions.CONFIG_ENV}:")


@pytest.fixture
def catalog_report(api, tmp_path):
    states = ("absent", "installed", "pending", "blocked", "modified", "unmanaged")
    report = {
        "schema": "installer.open-ocean.module-list.v1",
        "workspace": str(tmp_path),
        "modules": [
            {"id": state, "state": state, "target": f"modules/{state}", "pin": {"kind": "git-commit", "value": PIN}}
            for state in states
        ],
    }
    report["modules"][0]["name"] = "Example"
    report["modules"][2]["reason"] = "removal-pending"
    api[3]["catalog"] = report
    return report


@pytest.mark.parametrize("blocked", [False, True])
def test_catalog_states_and_actions(api, catalog_report, blocked):
    client, headers, calls, _, refreshes = api
    if blocked:
        catalog_report["blocked"] = {"reason": "workspace-locked", "message": "Workspace is locked"}
    response = client.get(CATALOG_URL, headers={"Authorization": headers["Authorization"]})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    rows = []
    actions = {} if blocked else {"absent": ["install"], "installed": ["remove"]}
    for row in catalog_report["modules"]:
        public = {key: value for key, value in row.items() if key not in {"id", "target"}}
        rows.append({**public, "catalog_id": row["id"], "actions": actions.get(row["state"], [])})
    expected = {"ok": True, "modules": rows}
    if blocked:
        expected["blocked"] = catalog_report["blocked"]
    assert response.json() == expected
    assert len(calls) == 1 and not refreshes
    endpoints = client.get("/api/gui/capabilities", headers=headers).json()["endpoints"]
    assert {
        "method": "GET", "path": CATALOG_URL, "kind": "read", "available": True, "auth": "device-bearer",
    } in endpoints


def test_catalog_requires_device(api):
    client, _, calls, _, _ = api
    assert client.get(CATALOG_URL).status_code == 401
    assert not calls


@pytest.mark.parametrize("exit_code", [2, 3])
def test_catalog_installer_input_errors(api, exit_code):
    client, headers, calls, state, _ = api
    message = "Could not read the catalog"
    if exit_code == 2:
        state.update(catalog_exit=exit_code, catalog=None, catalog_stderr=f"{message}\n")
    else:
        state.update(catalog_exit=exit_code, catalog={"message": message})
    response = client.get(CATALOG_URL, headers=headers)
    assert response.status_code == 422
    assert response.json()["detail"] == message
    assert len(calls) == 1


def test_catalog_timeout(api, catalog_report):
    client, headers, calls, state, _ = api
    state["catalog_timeout"] = True
    response = client.get(CATALOG_URL, headers=headers)
    assert response.status_code == 504
    assert response.json()["detail"] == "module_installer_timeout"
    assert len(calls) == 1


@pytest.mark.parametrize(("field", "value"), [
    ("modules", {}),
    ("schema", "installer.open-ocean.module-list.v2"),
    ("blocked", None),
    ("id", 1),
    ("state", "unknown"),
    ("state", []),
    ("pin", {"kind": "git-commit", "value": "invalid"}),
])
def test_catalog_rejects_malformed_reports(api, catalog_report, field, value):
    client, headers, calls, _, _ = api
    target = catalog_report if field in {"modules", "schema", "blocked"} else catalog_report["modules"][0]
    target[field] = value
    response = client.get(CATALOG_URL, headers=headers)
    assert response.status_code == 500
    assert response.json()["detail"] == "module_installer_response_invalid"
    assert len(calls) == 1
