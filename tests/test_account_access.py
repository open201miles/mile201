"""An explicitly requested, one-account status check with no real services."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_app import device_headers, local_client

from mile201.app import create_app

LOCAL = "/api/connections/check"
CHECK = "/api/connections/read-status"
PROFILES = {
    "mail": ("imaps://mail.example.invalid", {"service": "mail", "messages": 4, "unseen": 1}),
    "calendar": ("https://cal.example.invalid/user/demo/", {"service": "calendar"}),
}


def _setup(monkeypatch, kind, owner):
    prefix = "MILE201_" + kind.upper()
    monkeypatch.setenv(prefix + "_DEVICE_ID", owner)
    monkeypatch.setenv(prefix + "_LOGIN", "user@example.invalid")
    monkeypatch.setenv(prefix + "_ENDPOINT", PROFILES[kind][0])


def _client_id(client, auth):
    return client.get("/api/device-auth/me", headers=auth).json()["id"]


def _receipt(client, auth, kind):
    response = client.get(LOCAL, params={"service": kind}, headers=auth)
    assert response.status_code == 200 and response.json()["account_verified"] is False
    return response.json()


def _body(client, auth, kind):
    entry = _receipt(client, auth, kind)
    assert entry["scope"] == "local_capabilities" and entry["reason"] == "account_check_available"
    assert len(entry["binding"]) == 64
    return {"service": kind, "binding": entry["binding"], "confirm": True}


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        other = device_headers(client)
        for kind in PROFILES:
            _setup(monkeypatch, kind, _client_id(client, auth))
        client.app.state.db.upsert_module(module_id="connectors", enabled=True, status="available")
        backend = Mock()
        backend.get_password.return_value = "fixture-example"
        provider = Mock()
        provider.configured.return_value = True

        def verify(config, *, secret_adapter):
            assert secret_adapter.get_secret("username") == "user@example.invalid"
            assert secret_adapter.get_secret("password") == "fixture-example"
            assert config.auth_type == "password_ref"
            assert "fixture-example" not in repr(config)
            service = {"imap": "mail", "caldav": "calendar"}[config.connector_type]
            assert config.endpoint == PROFILES[service][0]
            return {**PROFILES[service][1], "status": "verified"}

        provider.check_account.side_effect = verify
        from mile201 import account_access
        monkeypatch.setattr(account_access, "_provider", lambda registry: (provider, SimpleNamespace))
        load = Mock(return_value=backend)
        monkeypatch.setattr(account_access, "_keyring", lambda: load)
        yield client, auth, other, provider, backend, load


@pytest.mark.parametrize("kind", PROFILES)
def test_account_access_is_local_until_confirmed_and_bound_to_one_device(accounts, kind):
    client, auth, other, provider, backend, load = accounts
    body = _body(client, auth, kind)
    assert "binding" not in _receipt(client, other, kind)
    assert client.get("/api/gui/capabilities").status_code == 401
    for headers in (other, auth):
        caps = client.get("/api/gui/capabilities", headers=headers).json()["endpoints"]
        available = [r for r in caps if r["path"] == CHECK]
        if headers == auth:
            assert len(available) == 1 and available[0]["method"] == "POST"
            assert available[0]["available"] and available[0]["auth"] == "device-bearer"
        else:
            assert not available
    assert client.post(CHECK, json=body).status_code == 401
    assert client.post(CHECK, json=body, headers=other).status_code == 404
    assert client.get(CHECK, headers=auth).status_code == 404
    provider.check_account.assert_not_called()
    load.assert_not_called()
    result = client.post(CHECK, json=body, headers=auth)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert result.json() == {"account_verified": True, "scope": "remote_status", **PROFILES[kind][1]}
    provider.check_account.assert_called_once()
    load.assert_called_once()
    backend.get_password.assert_called_once_with("org.open201miles.mile201." + kind + "." + body["binding"],
                                                "user@example.invalid")
    assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
    assert client.post(CHECK, headers=auth, json=body).status_code == 401
    assert provider.check_account.call_count == 1


@pytest.mark.parametrize("extra", [
    {"confirm": False}, {"confirm": "yes"}, {"confirm": 1}, {"confirm": None},
    {"service": "drive"}, {"service": ["mail"]}, {"binding": ""}, {"binding": 2},
    {"endpoint": "https://other.invalid/private"}, {"username": "demo"}, {"password": "unwanted"},
])
def test_unexpected_status_input_stops_before_provider_access(accounts, extra):
    client, auth, _, provider, _, load = accounts
    body = {**_body(client, auth, "mail"), **extra}
    response = client.post(CHECK, json=body, headers=auth)
    assert response.status_code == 400
    assert response.json() == {"detail": "choose_confirmed_account"}
    provider.check_account.assert_not_called()
    load.assert_not_called()


def test_invalid_or_duplicate_content_is_never_an_action(accounts):
    client, auth, _, provider, _, load = accounts
    body = _body(client, auth, "mail")
    template = json.dumps(body)
    assert client.post(CHECK + "?account=other", json=body, headers=auth).status_code == 400
    assert client.post(CHECK, content=template, headers={**auth, "Content-Type": "text/plain"}).status_code == 400
    for raw in ('{"confirm":false,' + template[1:], "[]", "broken", " " * 2049 + template):
        res = client.post(CHECK, content=raw, headers={**auth, "Content-Type": "application/json"})
        assert res.status_code == 400
    provider.check_account.assert_not_called()
    load.assert_not_called()


@pytest.mark.parametrize(("field", "value"), [
    ("LOGIN", "other@example.invalid"), ("ENDPOINT", "imaps://another.example.invalid"),
    ("DEVICE_ID", "a" * 32), ("DEVICE_ID", ""), ("LOGIN", ""),
])
def test_reconfigured_account_does_not_inherit_the_previous_choice(accounts, monkeypatch, field, value):
    client, auth, _, provider, _, load = accounts
    body = _body(client, auth, "mail")
    monkeypatch.setenv("MILE201_MAIL_" + field, value)
    result = client.post(CHECK, headers=auth, json=body)
    assert result.status_code == (409 if value and field != "DEVICE_ID" else 404)
    provider.check_account.assert_not_called()
    load.assert_not_called()


@pytest.mark.parametrize("reply", [
    {"status": "unavailable"}, {"status": "verified", "service": "calendar"},
    {"status": "verified", "service": "mail", "messages": True, "unseen": 0},
    {"status": "verified", "service": "mail", "messages": 1, "unseen": 2},
    {"status": "verified", "service": "mail", "messages": 1, "unseen": -1},
    {"status": "verified", "service": "mail", "messages": 1, "unseen": 0, "ok": False},
    {"status": "verified", "service": "mail", "messages": 1, "unseen": 0, "detail": "private"},
    RuntimeError("private"),
])
def test_unverified_status_never_returns_account_data(accounts, reply):
    client, auth, _, provider, _, _ = accounts
    body = _body(client, auth, "mail")
    provider.check_account.side_effect = [reply]
    result = client.post(CHECK, headers=auth, json=body)
    assert result.status_code == 503
    assert result.json() == {"detail": "account_status_unavailable"}
    assert provider.check_account.call_count == 1


def test_disabled_module_and_missing_keyring_never_open_a_provider(accounts, monkeypatch):
    from mile201 import account_access
    client, auth, _, provider, _, load = accounts
    body = _body(client, auth, "calendar")
    store = client.app.state.db
    store.upsert_module(module_id="connectors", enabled=False, status="available")
    assert client.post(CHECK, json=body, headers=auth).status_code == 404
    assert "binding" not in _receipt(client, auth, "calendar")
    store.upsert_module(module_id="connectors", enabled=True, status="available")
    monkeypatch.setattr(account_access, "_keyring", lambda: None)
    assert client.post(CHECK, json=body, headers=auth).status_code == 404
    assert "binding" not in _receipt(client, auth, "calendar")
    provider.check_account.assert_not_called()
    load.assert_not_called()


def test_unconfigured_and_legacy_hosts_do_not_offer_an_account(tmp_path, monkeypatch):
    for kind in PROFILES:
        monkeypatch.delenv(f"MILE201_{kind.upper()}_DEVICE_ID", raising=False)
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        assert not any(e["path"] == CHECK for e in client.get("/api/gui/capabilities", headers=auth).json()["endpoints"])
        assert client.post(CHECK, json={"service": "mail", "confirm": True, "binding": "a" * 64},
                           headers=auth).status_code == 404
    with local_client(create_app(workspace=tmp_path / "legacy", device_auth=False, auth_token="fictional")) as client:
        assert client.post(CHECK, json={}, headers={"Authorization": "Bearer fictional"}).status_code == 405
        assert CHECK not in client.app.openapi()["paths"]


def test_configuration_changed_while_provider_was_answering_discards_the_reply(accounts, monkeypatch):
    client, auth, _, provider, _, _ = accounts
    body = _body(client, auth, "mail")
    original = provider.check_account.side_effect

    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        monkeypatch.setenv("MILE201_MAIL_ENDPOINT", "imaps://new.example.invalid")
        return result

    provider.check_account.side_effect = changed
    result = client.post(CHECK, json=body, headers=auth)
    assert result.status_code == 409
    assert result.json() == {"detail": "account_choice_changed"}

@pytest.mark.parametrize(("kind", "value"), [
    ("mail", "a,b"), ("mail", "name%example.invalid"), ("mail", "bad:login"),
    ("calendar", "bad:login"), ("calendar", "part:other:field"),
])
def test_unsupported_login_never_offers_a_check(accounts, monkeypatch, kind, value):
    client, auth, _, provider, _, load = accounts
    choice = _body(client, auth, kind)
    monkeypatch.setenv("MILE201_" + kind.upper() + "_LOGIN", value)
    assert "binding" not in _receipt(client, auth, kind)
    assert client.post(CHECK, json=choice, headers=auth).status_code == 404
    provider.check_account.assert_not_called()
    load.assert_not_called()


@pytest.mark.parametrize(("platform", "module", "name"), [
    ("darwin", "keyring.backends.macOS", "Keyring"),
    ("linux", "keyring.backends.SecretService", "Keyring"),
    ("win32", "keyring.backends.Windows", "WinVaultKeyring"),
])
def test_native_backend_resolution_only_loads_the_requested_class(monkeypatch, platform, module, name):
    from mile201 import account_access
    native = Mock()
    importer = Mock(return_value=SimpleNamespace(**{name: native}))
    monkeypatch.setattr(account_access, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(account_access, "importlib", SimpleNamespace(import_module=importer))
    assert account_access._keyring() is native
    importer.assert_called_once_with(module)
    native.assert_not_called()
    importer.side_effect = ImportError
    assert account_access._keyring() is None
    assert importer.call_count == 2
    monkeypatch.setattr(account_access, "sys", SimpleNamespace(platform="other"))
    assert account_access._keyring() is None
    assert importer.call_count == 2


def test_a_messaging_adapter_alone_is_not_an_account_provider(monkeypatch):
    from mile201 import account_access
    empty = Mock(return_value=SimpleNamespace())
    monkeypatch.setattr(account_access, "importlib", SimpleNamespace(import_module=empty))
    registry = Mock()
    registry.get_loaded_module.return_value = None
    assert account_access._provider(registry) is None
    empty.assert_not_called()
    registry.get_loaded_module.return_value = SimpleNamespace(__name__="connectors", ConnectorConfig=dict)
    assert account_access._provider(registry) is None
    empty.assert_called_once_with("connectors.account_check")
    empty.return_value = SimpleNamespace(check_account=Mock(), configured=Mock())
    assert account_access._provider(registry) == (empty.return_value, dict)
    empty.return_value.check_account.assert_not_called()


@pytest.mark.parametrize("revoke", [True, False])
def test_a_pending_read_excludes_another_and_rechecks_device_revocation(accounts, revoke):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    client, auth, _, provider, _, _ = accounts
    mail = _body(client, auth, "mail")
    calendar = _body(client, auth, "calendar")
    entered, finish = Event(), Event()
    verify = provider.check_account.side_effect

    def wait_for_decision(*args, **kwargs):
        result = verify(*args, **kwargs)
        entered.set()
        assert finish.wait(15)
        return result

    provider.check_account.side_effect = wait_for_decision
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.post, CHECK, json=mail, headers=auth)
        try:
            assert entered.wait(10)
            other = client.post(CHECK, json=calendar, headers=auth)
            assert other.status_code == 409 and other.json() == {"detail": "account_check_running"}
            provider.check_account.assert_called_once()
            if revoke:
                assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
        finally:
            finish.set()
        status = future.result(timeout=15)
    if revoke:
        assert status.status_code == 401 and "messages" not in status.text
        assert client.post(CHECK, json=mail, headers=auth).status_code == 401
        provider.check_account.assert_called_once()
    else:
        assert status.status_code == 200 and status.json()["messages"] == 4
        assert client.post(CHECK, json=calendar, headers=auth).status_code == 200
        assert provider.check_account.call_count == 2

@pytest.mark.parametrize("kind", ["mail", "calendar"])
@pytest.mark.parametrize("change", ["logout", "device", "login", "endpoint", "module"])
@pytest.mark.parametrize("phase", ["prepare", "return"])
def test_choice_must_still_apply_after_configuration_check(accounts, monkeypatch, kind, change, phase):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    client, auth, peer, provider, _, _ = accounts
    choice = _body(client, auth, kind)
    other = _client_id(client, peer)
    entered, finish = Event(), Event()

    def delayed(config):
        if provider.check_account.called == (phase == "return"):
            entered.set()
            assert finish.wait(15)
        return True

    provider.configured.side_effect = delayed
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(client.post, CHECK, json=choice, headers=auth)
        try:
            assert entered.wait(10)
            if change == "logout":
                assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
            elif change == "module":
                client.app.state.db.upsert_module(module_id="connectors", enabled=False, status="disabled")
            else:
                endpoint = PROFILES[kind][0].replace("example.invalid", "new.example.invalid")
                field, value = {"device": ("DEVICE_ID", other), "login": ("LOGIN", "other@example.invalid"),
                                "endpoint": ("ENDPOINT", endpoint)}[change]
                monkeypatch.setenv("MILE201_" + kind.upper() + "_" + field, value)
        finally:
            finish.set()
        result = future.result(timeout=15)
    assert provider.check_account.call_count == int(phase == "return")
    assert result.status_code == (401 if change == "logout" else 409)
    assert "account_verified" not in result.text and "messages" not in result.text

@pytest.mark.parametrize("kind", ["mail", "calendar"])
@pytest.mark.parametrize("change", ["logout", "device", "login", "endpoint", "module"])
def test_delayed_keyring_does_not_hand_back_an_obsolete_secret(accounts, monkeypatch, kind, change):
    client, auth, peer, provider, backend, _ = accounts
    choice = _body(client, auth, kind)
    other = _client_id(client, peer)
    use = []

    def delayed(*_):
        if change == "logout":
            assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
        elif change == "module":
            client.app.state.db.upsert_module(module_id="connectors", enabled=False, status="disabled")
        else:
            endpoint = PROFILES[kind][0].replace("example.invalid", "new.example.invalid")
            field, value = {"device": ("DEVICE_ID", other), "login": ("LOGIN", "other@example.invalid"),
                            "endpoint": ("ENDPOINT", endpoint)}[change]
            monkeypatch.setenv("MILE201_" + kind.upper() + "_" + field, value)
        return "fixture-example"

    def read(config, *, secret_adapter):
        if secret_adapter.get_secret("password"):
            use.append(True)
        return {"status": "unavailable"}

    backend.get_password.side_effect = delayed
    provider.check_account.side_effect = read
    reply = client.post(CHECK, json=choice, headers=auth)
    assert not use
    assert reply.status_code == (401 if change == "logout" else 409)
    assert "fixture-example" not in reply.text
