import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from mile201 import module_actions
from mile201.app import create_app
from test_app import device_headers, local_client

ORIGIN = "http://127.0.0.1:8000"
CATALOG_ID = "lock-master"
PIN = "a" * 40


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

    def run(args, **options):
        calls.append(args)
        assert args[1:3] == [str(installer), "module"]
        assert args[5:7] == ["--workspace", str(tmp_path)]
        assert args[7:9] == ["--bundles-root", str(bundles)]
        for option, path in (
            ("--component-bindings", bundles / "marker" / "component-bindings.json"),
            ("--source-pins", installer.parent / "architecture" / "marker.source-pins.v1.json"),
            ("--skills-registry", tmp_path / "skills" / "registry" / "components.json"),
        ):
            assert args[args.index(option) + 1] == str(path)
        assert "--json" in args
        assert options["cwd"] == installer.parent
        assert options["timeout"] == module_actions.INSTALLER_TIMEOUT
        assert not options.get("shell")
        code = installer_state["exit"] if "--apply" in args else installer_state.get("preview_exit", 0)
        report = {
            "action": args[3], "module": {"id": args[4]},
            "pin": {"kind": "git-commit", "value": installer_state["pin"]},
            "result": "failed" if code else "ok",
        }
        return subprocess.CompletedProcess(args, code, json.dumps(report), "")

    monkeypatch.setattr(app.state.adapters, "sync_to_db", sync)
    monkeypatch.setattr(module_actions.subprocess, "run", run)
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
    assert len(calls) == 3 and "--apply" not in calls[1] and "--apply" in calls[2]
    assert refreshes == [client.app.state.db]
    assert client.post(path, headers=headers, json=payload).status_code == 409
    assert len(calls) == 3 and len(refreshes) == 1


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


def test_pin_changed_before_apply(api):
    client, headers, calls, state, refreshes = api
    payload = _preview(client, headers)
    state["pin"] = "b" * 40
    response = client.post("/api/modules/install/apply", json=payload, headers=headers)
    assert response.status_code == 409 and response.json()["detail"] == "module_preview_pin_changed"
    assert len(calls) == 2 and all("--apply" not in call for call in calls)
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
    assert len(calls) == 3 and not refreshes


def test_missing_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv(module_actions.CONFIG_ENV, raising=False)
    with local_client(create_app(workspace=tmp_path)) as client:
        headers = {**device_headers(client), "Origin": ORIGIN}
        response = client.post("/api/modules/install/preview", json={"catalog_id": CATALOG_ID}, headers=headers)
        assert response.status_code == 503
        assert module_actions.CONFIG_ENV in response.json()["detail"]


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
