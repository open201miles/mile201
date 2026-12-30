"""Explicit device-owned assignment of a private interface. No network service is used."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_agent_profiles import AGENTS, _setup
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_gui_chat import CHAT, local_provider
from test_roles import INSTALL_SCHEMA, MANIFEST, MODULE, MODULE_SCHEMA, REPORT_SCHEMA, _git, _module

from mile201.app import create_app
from mile201.telegram_receipt import Settings

SLOTS = "/api/slots"
INBOX = "telegram_inbox"
ORIGIN = "https://github.com/open201miles/connectors"
ENTRY = {
    "id": INBOX, "label": "Telegram", "surface": "connector",
    "default_integrated_roles": ["personal-assistant", "ticket-master", "boss-coordinator"],
    "allow_unassigned": True, "supports_fallbacks": False, "preoccupied_on_install": False,
}
HEADER = "X-Mile201-Telegram-Binding"


def _bind(root, revision):
    binding = {
        "catalog_id": "connectors", "provider_verified": True, "placement_id": "connectors",
        "provider_manifest": MANIFEST, "commit": revision, "repository": ORIGIN,
        "verification": {"provider_id": "connectors", "head": revision, "repository": ORIGIN},
    }
    tx = {
        "schema": REPORT_SCHEMA, "apply": True, "verify": {"all_ok": True},
        "components": [{"ref": "module:connectors", "kind": "module", "status": "resolved",
                        "detail": {"binding": binding}}],
    }
    path = root / "ocean.install.json"
    path.write_text(json.dumps({"schema": INSTALL_SCHEMA, "workspace": str(root), "plan": {"transaction": tx}}),
                    encoding="utf-8")
    return path


def _commit(repo, version="1.2.2", entries=None):
    data = {
        "schema": MODULE_SCHEMA, "id": "connectors", "version": version, "visibility": "public",
        "source_of_truth": {"type": "git-repository", "path": ".", "repository": ORIGIN},
        "interface_slots": [ENTRY] if entries is None else entries,
    }
    (repo / MANIFEST).write_text(json.dumps(data), encoding="utf-8")
    _git(repo, "add", MANIFEST)
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "module")
    return _git(repo, "rev-parse", "HEAD")


def _view(state, *, auth=None):
    response = state.client.get(SLOTS, headers=auth or state.owner)
    assert response.status_code == 200 and response.headers["X-GUI-Auth-Mode"] == "device"
    assert "no-store" in response.headers["cache-control"]
    assert INBOX not in response.json()["slots"]
    return response.json().get("telegram")


def _edit(state, view, choice=None, *, auth=None, **extra):
    updates = {"action": "assign" if choice is not None else "clear", "confirmed": True,
               "expected_generation": view["generation"], **({"choice": choice} if choice is not None else {}), **extra}
    return state.client.post(SLOTS, headers=auth or state.owner, json={"slot_id": INBOX, "updates": updates})


def _assign(state, index=0):
    view = _view(state)
    choice = view["choices"][index]
    response = _edit(state, view, choice["fingerprint"])
    assert response.status_code == 200, response.text
    result = response.json()["telegram"]
    assert result == _view(state) and result["state"] == "assigned"
    assert result["generation"] != view["generation"] and result["selected"] == choice["fingerprint"]
    return result, choice


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    root = tmp_path_factory.mktemp("inboxes")
    _, role = _module(root)
    repo = root / "modules" / "connectors"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "remote", "add", "origin", ORIGIN + ".git")
    return root, role, _commit(repo)


@pytest.fixture
def ready(tmp_path, template, monkeypatch):
    import shutil

    pytest.importorskip("agents_heart.interfaces")
    pytest.importorskip("miles201_chat")
    from mile201 import routines, telegram_service

    monkeypatch.setattr(routines.Routines, "open", lambda _: None)
    monkeypatch.setattr(telegram_service, "_provider", lambda: (object, object))
    root = tmp_path.resolve()
    source, role, revision = template
    shutil.copytree(source / "modules", root / "modules")
    receipt = _bind(root, revision)
    directory = root / "dedicated"
    directory.mkdir(mode=0o700)
    cfg = directory / "settings.json"
    monkeypatch.setenv("MILE201_TELEGRAM_DIRECTORY", str(directory))
    with local_provider() as (config, calls):
        def factory():
            return create_app(workspace=root, gui_chat_config=config, role_module_pins=(f"{MODULE}={role}",))

        with local_client(factory()) as client:
            owner, peer = device_headers(client), device_headers(client)
            device = client.get("/api/device-auth/me", headers=owner).json()["id"]
            settings = {"port": 8000, "bot_id": 9876543, "owner": "24680135", "device_id": device,
                        "slot": INBOX, "permissions": ["chat"]}
            cfg.write_text(json.dumps(settings), encoding="utf-8")
            for name in ("first", "second"):
                result = client.post(BLUEPRINTS, headers=owner, json=_payload(name=name, title="Robin"))
                assert result.status_code == 200, result.text
                assert _setup(client, owner, result.json()["id"]).status_code == 200
            yield SimpleNamespace(
                client=client, owner=owner, peer=peer, settings=settings, cfg=cfg, calls=calls, factory=factory,
                repo=root / "modules" / "connectors", revision=revision, receipt=receipt, root=root,
            )


def test_dedicated_slot_is_chat_only(tmp_path):
    tmp_path.chmod(0o700)
    settings = {"port": 8000, "bot_id": 123, "owner": "19", "device_id": "d" * 32,
                "slot": INBOX, "permissions": ["chat"]}
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    assert Settings.load(tmp_path).slot == INBOX
    path.write_text(json.dumps(dict(settings, permissions=["chat", "create_task"])), encoding="utf-8")
    with pytest.raises(ValueError):
        Settings.load(tmp_path)


def test_reserved_interface_never_falls_through_to_generic_slots(tmp_path, monkeypatch):
    monkeypatch.delenv("MILE201_TELEGRAM_DIRECTORY", raising=False)
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        response = client.post(SLOTS, headers=auth, json={"slot_id": INBOX, "updates": {"enabled": True}})
        assert response.status_code in (403, 404, 422)
        assert INBOX not in client.app.state.db.get_kv("runtime.slots", {})
        assert "telegram" not in client.get(SLOTS, headers=auth).json()


def test_explicit_choice_is_private_durable_and_grants_nothing(ready):
    s = ready
    before = s.client.get(AGENTS, headers=s.owner).json()
    view = _view(s)
    assert view and view["state"] == "unassigned" and view["selected"] is None
    assert [x["name"] for x in view["choices"]] == ["Robin", "Robin"]
    assert len({x["fingerprint"] for x in view["choices"]}) == 2
    assert view["source"] == {"module_id": "connectors", "commit": s.revision, "version": "1.2.2"}
    assert _view(s, auth=s.peer) is None and "telegram" not in s.client.get(SLOTS).json()
    first = view["choices"][0]["fingerprint"]
    assert _edit(s, view, first, auth=s.peer).status_code == 403
    assert _edit(s, view, first, confirmed=1).status_code == 422
    assert _edit(s, view, first, enabled=True).status_code == 422
    assert _edit(s, view, "f" * 64).status_code == 409
    active, second = _assign(s, 1)
    assert _edit(s, view, first).status_code == 409
    assert _edit(s, active, auth=s.peer).status_code == 403
    assert _view(s) == active and second["agent_id"].endswith("-2")
    for secret in (s.settings["owner"], str(s.settings["bot_id"]), s.settings["device_id"], str(s.root),
                   Settings.load(s.cfg.parent).binding, "persona_prompt"):
        assert secret not in json.dumps(active)
    assert INBOX not in s.client.app.state.db.get_kv("runtime.slots", {})
    assert before == s.client.get(AGENTS, headers=s.owner).json()
    with local_client(s.factory()) as other:
        assert other.get(SLOTS, headers=s.owner).json()["telegram"] == active
    assert _edit(s, active).status_code == 200
    cleared = _view(s)
    assert cleared["state"] == "unassigned" and cleared["generation"] != view["generation"]
    assert _edit(s, view, first).status_code == 409
    assert not s.calls


def test_two_tabs_cannot_silently_replace_a_choice(ready):
    s = ready
    view = _view(s)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda x: _edit(s, view, x["fingerprint"]), view["choices"]))
    assert sorted(result.status_code for result in results) == [200, 409]
    winner = next(x for x in results if x.status_code == 200).json()["telegram"]
    assert _view(s) == winner


@pytest.mark.parametrize("event", ["missing", "receipt", "worktree", "new", "duplicate", "changed", "role", "device"])
def test_changed_origin_or_permission_never_selects_a_different_agent(ready, event):
    s = ready
    active, choice = _assign(s)
    if event == "missing":
        s.receipt.rename(s.root / "previous.json")
    elif event == "receipt":
        data = json.loads(s.receipt.read_text(encoding="utf-8"))
        data["plan"]["transaction"]["verify"]["all_ok"] = False
        s.receipt.write_text(json.dumps(data), encoding="utf-8")
    elif event == "worktree":
        (s.repo / MANIFEST).write_text("{}", encoding="utf-8")
    elif event == "new":
        _bind(s.root, _commit(s.repo, "1.2.3"))
    elif event == "duplicate":
        _bind(s.root, _commit(s.repo, entries=[ENTRY, ENTRY]))
    elif event == "changed":
        s.cfg.write_text(json.dumps(dict(s.settings, owner="24680136")), encoding="utf-8")
    elif event == "device":
        s.cfg.write_text(json.dumps(dict(s.settings, device_id="c" * 32)), encoding="utf-8")
    else:
        body = _payload(name="first", title="Changed", expected_version=1)
        assert s.client.post(BLUEPRINTS, headers=s.owner, json=body).status_code == 200
    view = _view(s)
    assert view["state"] == "paused" and view["selected"] is None
    assert _edit(s, active, choice["fingerprint"]).status_code == 409
    assert _edit(s, view).status_code == 200
    assert not s.calls


def test_generation_is_checked_before_model_access(ready):
    s = ready
    active, chosen = _assign(s, 1)
    auth = {**s.owner, HEADER: Settings.load(s.cfg.parent).binding}
    assert _view(s, auth=auth)["target_verified"] is True
    assert _view(s, auth={**s.owner, HEADER: "a" * 64})["target_verified"] is False
    body = {"prompt": "Hello", "chat_id": f"slot:{chosen['chat_slot_id']}:" + "a" * 32,
            "interface_assignment": active["generation"]}
    def post(**changes):
        return s.client.post(CHAT, headers=auth, json={**body, **changes})

    assert post(chat_id="gui-web").status_code == 409
    assert post(interface_assignment=None).status_code == 422
    assert post(interface_assignment="b" * 32).status_code == 409
    assert not s.calls
    result = post()
    assert result.status_code == 200 and result.json()["interface_assignment"] == active["generation"]
    assert len(s.calls) == 1
    assert _edit(s, active).status_code == 200
    again, _ = _assign(s, 1)
    assert again["generation"] != active["generation"]
    assert post().status_code == 409 and len(s.calls) == 1


def test_idle_model_must_not_consume_a_private_message(ready, monkeypatch):
    s = ready
    active, _ = _assign(s)
    monkeypatch.delenv("MILE201_GUI_CHAT_MODEL", raising=False)
    monkeypatch.delenv("MILE201_GUI_CHAT_BASE_URL", raising=False)
    pins = s.client.app.state.blueprints.library.declared_pins
    with local_client(create_app(workspace=s.root, role_module_pins=pins)) as off:
        check = off.get(SLOTS, headers=s.owner).json()["telegram"]
        assert check["state"] == "paused" and check["reason"] == "model"
        assert not check["choices"] and check["generation"] == active["generation"]
    assert not s.calls


def test_rematerialization_cannot_reuse_previous_choice(ready):
    s = ready
    active, chosen = _assign(s)
    version = s.client.get(AGENTS, headers=s.owner).json()["configuration_version"]
    response = s.client.post(f"/api/agents/{chosen['agent_id']}/display-name", headers=s.owner,
                             json={"configuration_version": version, "display_name": "New"})
    assert response.status_code == 200, response.text
    now = _view(s)
    assert now["state"] == "paused" and now["choices"][0]["profile_version"] > chosen["profile_version"]
    assert _edit(s, active, chosen["fingerprint"]).status_code == 409


@pytest.mark.parametrize("phase", ["queued", "completed"])
def test_assignment_must_survive_model_wait_and_completion(ready, monkeypatch, phase):
    import asyncio

    from mile201 import gui_chat

    s = ready
    active, choice = _assign(s)
    auth = {**s.owner, HEADER: Settings.load(s.cfg.parent).binding}
    slot = choice["chat_slot_id"]
    body = {"prompt": "Synthetic", "chat_id": f"slot:{slot}:" + "a" * 32,
            "interface_assignment": active["generation"]}
    original = gui_chat._ForegroundModel.chat

    async def intervening_call(provider, *args, **kwargs):
        if phase == "queued":
            assert (await asyncio.to_thread(_edit, s, active)).status_code == 200
        result = await original(provider, *args, **kwargs)
        if phase == "completed":
            assert (await asyncio.to_thread(_edit, s, active)).status_code == 200
        return result

    monkeypatch.setattr(gui_chat._ForegroundModel, "chat", intervening_call)
    response = s.client.post(CHAT, headers=auth, json=body)
    assert response.status_code == 409 and response.json()["detail"] == "telegram_assignment_changed"
    assert len(s.calls) == (0 if phase == "queued" else 1)
    history = s.client.get("/api/chat-control/history", headers=s.owner, params={"slot_id": slot}).json()
    assert history["sessions"] == []


def test_revocation_during_access_verification_prevents_inference(ready, monkeypatch):
    from threading import Event

    from mile201 import gui_chat

    s = ready
    active, choice = _assign(s)
    auth = {**s.owner, HEADER: Settings.load(s.cfg.parent).binding}
    body = {"prompt": "Synthetic", "chat_id": f"slot:{choice['chat_slot_id']}:" + "c" * 32,
            "interface_assignment": active["generation"]}
    checking, resume = Event(), Event()
    original = gui_chat.authenticate_device

    def final_access_check(*args):
        checking.set()
        assert resume.wait(40)
        return original(*args)

    monkeypatch.setattr(gui_chat, "authenticate_device", final_access_check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(s.client.post, CHAT, headers=auth, json=body)
        try:
            assert checking.wait(40)
            assert _edit(s, active).status_code == 200
        finally:
            resume.set()
        response = future.result(timeout=40)
    assert response.status_code == 409
    assert not s.calls


def test_unrelated_settings_do_not_remove_or_activate_legacy_inbox_values(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        old = {"enabled": True, "model": "unused"}
        client.app.state.db.set_kv("runtime.slots", {INBOX: old})
        body = {"slot_id": "assistant_primary", "updates": {"enabled": False}}
        result = client.post(SLOTS, headers=auth, json=body)
        assert result.status_code == 200 and INBOX not in result.json()["slots"]
        assert INBOX not in client.get(SLOTS, headers=auth).json()["slots"]
        assert client.app.state.db.get_kv("runtime.slots", {}).get(INBOX) == old


def test_only_the_verified_bridge_receives_the_durable_assignment_time(ready, monkeypatch):
    s = ready
    from mile201 import telegram_assignment

    auth = {**s.owner, HEADER: Settings.load(s.cfg.parent).binding}
    assert "assigned_at" not in _view(s, auth=auth)
    monkeypatch.setattr(telegram_assignment, "_utc_now", lambda: "2026-01-01T00:00:00.820000+00:00")
    first, _ = _assign(s)
    assert "assigned_at" not in first
    assert "assigned_at" not in _view(s, auth={**s.owner, HEADER: "a" * 64})
    assert _view(s, auth=auth)["assigned_at"] == 1767225600
    monkeypatch.setattr(telegram_assignment, "_utc_now", lambda: "2026-01-01T00:00:10.050000+00:00")
    assert _view(s, auth=auth)["assigned_at"] == 1767225600
    assert _edit(s, first).status_code == 200
    assert "assigned_at" not in _view(s, auth=auth)
    again, __ = _assign(s)
    assert first["selected"] == again["selected"] and first["generation"] != again["generation"]
    assert _view(s, auth=auth)["assigned_at"] == 1767225610


def test_each_read_rechecks_the_role_library_once_for_all_profiles(ready, monkeypatch):
    s = ready
    from mile201.roles import RoleLibrary

    original = RoleLibrary.current
    checks = []

    def count(library, *, verify=False):
        if verify:
            checks.append(True)
        return original(library, verify=verify)

    monkeypatch.setattr(RoleLibrary, "current", count)
    first = _view(s)
    assert len(first["choices"]) == 2 and len(checks) == 1
    assert _view(s) == first and len(checks) == 2
    selected = first["choices"][1]["fingerprint"]
    assert _edit(s, first, selected).status_code == 200 and len(checks) == 3
    # Change the role repository between requests, leaving the connector unchanged.
    _git(s.root / "modules" / MODULE, "remote", "set-url", "origin", "https://example.invalid/elsewhere")
    current = _view(s)
    assert current["state"] == "paused" and current["choices"] == []
    assert len(checks) == 4 and not s.calls
