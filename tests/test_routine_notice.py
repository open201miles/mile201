"""An approval covers one future appointment without any free text or routing powers."""

import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest
from test_agent_profiles import _setup
from test_app import device_headers
from test_roles import _module
from test_routines import BRIEFING, TRIGGERS, _agent, _ended, _host, _round, _schedule, _tasks

from mile201 import routine_notice as notice
from mile201.routines import Routines

PATH = "/api/routines/notice"
CAPS = "/api/gui/capabilities"


@pytest.fixture(scope="module")
def role_template(tmp_path_factory):
    # Only the initial role repository is identical across notice scenarios.
    template = tmp_path_factory.mktemp("notice-role")
    _module(template)
    return template / "modules"


@pytest.fixture
def workspace(tmp_path, monkeypatch, role_template):
    monkeypatch.setattr(Routines, "open", lambda self: None)
    # Copy the full repository, including Git objects, without sharing writable files.
    shutil.copytree(role_template, tmp_path / "modules")
    return tmp_path


@contextmanager
def _ready(directory, monkeypatch, *, text="PRIVATE", configure=True, installed=False):
    log = SimpleNamespace(lookups=[], checks=[], deliveries=[], closes=0, connected=True, reported=True,
                          during_connect=None, before_get=None)

    class Vault:
        def get_password(self, namespace, login):
            log.lookups.append((namespace, login))
            if log.before_get:
                log.before_get()
            return "synthetic-only"

    class Channel:
        def __init__(self, config, secret_adapter):
            assert config.connector_type == "telegram"
            assert config.options == {"owner_chat_id": "42"}
            assert config.auth_config == {"_secret_refs": {"bot_token": "notice"}}
            assert secret_adapter.get_secret("unknown") == ""
            assert secret_adapter.get_secret("notice") == "synthetic-only"

        def connect(self):
            log.checks.append(1)
            if log.during_connect:
                log.during_connect()
            return log.connected

        def send_private_notice(self, recipient, content, *, expected_bot_id):
            log.deliveries.append((recipient, content, expected_bot_id))
            if isinstance(log.reported, Exception):
                raise log.reported
            return log.reported

        def disconnect(self):
            log.closes += 1

    monkeypatch.setattr(notice, "_keyring", lambda: Vault)
    if not installed:
        monkeypatch.setattr(notice, "_provider", lambda registry: (SimpleNamespace, Channel))
    for part in ("DEVICE_ID", "BOT_ID", "CHAT_ID"):
        monkeypatch.delenv("MILE201_TELEGRAM_" + part, raising=False)
    with _host(directory) as (client, owner, calls, release):
        agent = _agent(client, owner)
        item = _schedule(client, owner, agent, text=text)
        log.device = client.get("/api/device-auth/me").json()["id"]
        log.agent = agent
        log.change = {"trigger_id": BRIEFING, "revision": item["revision"],
                      "agent_id": f"system-blueprint-{agent}"}
        log.owner, log.calls, log.release = owner, calls, release
        if configure:
            monkeypatch.setenv("MILE201_TELEGRAM_DEVICE_ID", log.device)
            monkeypatch.setenv("MILE201_TELEGRAM_BOT_ID", "501")
            monkeypatch.setenv("MILE201_TELEGRAM_CHAT_ID", "42")
        control = client.app.state.routines.notices
        if not installed:
            # The in-memory channel also needs its own module record in a minimal host.
            monkeypatch.setattr(control, "modules", lambda: [
                {"id": "connectors", "enabled": True, "status": "available"},
            ])
        yield client, log, control


def _caps(client, headers=None):
    records = client.get(CAPS, headers=headers).json()["endpoints"]
    return sorted(item["method"] for item in records if item["path"] == PATH and item["available"] is True)


def _offer(client, log, event="result", language="de"):
    reply = client.post(PATH, json={**log.change, "action": "preview", "event": event, "language": language})
    assert reply.status_code == 200, reply.text
    data = reply.json()
    assert data["state"] == "preview"
    assert data["event"] == event and data["language"] == language
    assert data["target"] == {"chat_id": "42", "bot_id": "501"}
    assert data["profile_version"] == 1 and data["blueprint_version"] == 1
    assert data["expires_in"] == 120 and data["window_seconds"] == 7 * 86400
    assert "PRIVATE" not in reply.text and "synthetic-only" not in reply.text
    return {**log.change, "action": "allow", "offer": data["offer"], "confirm": True,
            "event": event, "language": language}


def _allow(client, log, *args):
    reply = client.post(PATH, json=_offer(client, log, *args))
    assert reply.status_code == 200, reply.text
    answer = reply.json()
    assert answer["state"] == "waiting" and len(answer["id"]) == 32
    assert not log.lookups and not log.checks and not log.deliveries
    return answer["id"]


def _drive(client, status, *, until=4):
    deadline = time.monotonic() + until
    while time.monotonic() < deadline:
        client.app.state.routines.notices.advance()
        view = client.get(PATH)
        if view.status_code == 200 and view.json()["state"] == status:
            return view.json()
        time.sleep(0.01)
    raise AssertionError((status, view.text))


def _cancel(client, tag):
    return client.post(PATH, json={"action": "revoke", "id": tag})


@pytest.mark.parametrize("entries", [[], [{"id": "connectors", "enabled": False, "status": "available"}],
                                     [{"id": "connectors", "enabled": True, "status": "unavailable"}]])
def test_module_must_be_present_and_enabled_even_with_a_test_channel(workspace, monkeypatch, entries):
    with _ready(workspace, monkeypatch) as (client, log, control):
        assert _caps(client) == ["GET", "POST"]
        monkeypatch.setattr(control, "modules", lambda: entries)
        assert not _caps(client)
        assert client.get(PATH).status_code == 404
        assert client.post(PATH, json={**log.change, "action": "preview", "event": "due",
                                       "language": "de"}).status_code == 404
        assert not log.lookups and not log.checks and not log.deliveries


def test_removing_the_module_during_connect_prevents_delivery(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        _allow(client, log, "due")
        log.during_connect = lambda: monkeypatch.setattr(control, "modules", lambda: [])
        _round(client, seconds=901)
        control.advance()
        for _ in range(120):
            if log.closes:
                break
            time.sleep(0.02)
        assert log.closes == 1 and len(log.lookups) == len(log.checks) == 1
        assert not log.deliveries and not _caps(client)


def test_default_does_not_reveal_or_attempt_delivery(workspace, monkeypatch):
    with _ready(workspace, monkeypatch, configure=False) as (client, log, control):
        assert not _caps(client)
        assert client.get(PATH).status_code == 404
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"
        control.advance()
        assert not log.lookups and not log.deliveries


def test_only_configured_owner_can_prepare_and_revoke(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        assert _caps(client) == ["GET", "POST"]
        assert client.get(PATH).json() == {"state": "idle"}
        peer = device_headers(client)
        assert not _caps(client, peer)
        assert client.get(PATH, headers=peer).status_code == 404
        assert client.get(PATH, headers={"Authorization": "Bearer unavailable"}).status_code == 401
        offer = _offer(client, log)
        assert client.post(PATH, json=offer, headers=peer).status_code == 404
        reply = client.post(PATH, json=offer).json()
        tag = reply["id"]
        assert client.post(PATH, json=offer).status_code == 409
        assert client.post(PATH, json={"action": "revoke", "id": tag}, headers=peer).status_code == 404
        assert _cancel(client, "0" * 32).status_code == 409
        assert _cancel(client, tag).json()["state"] == "revoked"
        assert client.post(PATH, json=offer).status_code == 409
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"
        control.advance()
        assert not log.lookups and not log.deliveries


@pytest.mark.parametrize("event,language,text,expected", [
    ("result", "de", "PRIVATE", "Ein geplanter Lauf ist abgeschlossen. Prüfe das Ergebnis in mile201."),
    ("result", "en", "PRIVATE", "A scheduled run has finished. Check the result in mile201."),
    ("due", "de", "PRIVATE", "Ein geplanter Lauf ist fällig. Öffne mile201 für die Details."),
    ("due", "en", "PRIVATE", "A scheduled run is due. Open mile201 for details."),
    ("error", "de", "PRIVATE", None),
    ("error", "de", "TOOLS", "Ein geplanter Lauf ist fehlgeschlagen. Prüfe den Status in mile201."),
    ("result", "en", "TOOLS", "A scheduled run failed. Check the status in mile201."),
])
def test_one_future_appointment_no_task_or_output(workspace, monkeypatch, event, language, text, expected):
    with _ready(workspace, monkeypatch, text=text) as (client, log, control):
        status = "blocked" if text == "TOOLS" else "review"
        tag = _allow(client, log, event, language)
        control.advance()
        assert not log.lookups
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == status
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: control.advance(), range(16)))
        view = _drive(client, "sent" if expected else "skipped")
        assert view["id"] == tag
        assert _cancel(client, tag).status_code == 409
        _round(client, seconds=1801)
        assert _ended(client, _tasks(client)[-1]["id"])["status"] == status
        _drive(client, view["state"])
        assert len(log.calls) == 2
        assert log.deliveries == ([("42", expected, 501)] if expected else [])
        assert log.closes == len(log.lookups) == len(log.checks) == int(bool(expected))
        if expected:
            assert log.lookups == [(notice._target().key, "501")]


@pytest.mark.parametrize("outcome", [False, 1, None, OSError("PRIVATE")])
def test_uncertain_notice_is_never_replayed(workspace, monkeypatch, outcome):
    with _ready(workspace, monkeypatch) as (client, log, control):
        log.reported = outcome
        _allow(client, log, "due")
        _round(client, seconds=901)
        for _ in range(3):
            assert "PRIVATE" not in str(_drive(client, "unconfirmed"))
        assert len(log.deliveries) == 1 and log.closes == 1
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"


@pytest.mark.parametrize("changes", [
    {"confirm": False}, {"confirm": 1}, {"event": "due"}, {"language": "en"}, {"chat_id": 45},
    {"trigger_id": "other"}, {"revision": True}, {"revision": 2}, {"agent_id": "system-blueprint-9"},
    {"offer": "x"}, {"offer": "0" * 32}, {"message": "Hello"}, {"event": ["result"]},
])
def test_approval_is_exact(workspace, monkeypatch, changes):
    with _ready(workspace, monkeypatch) as (client, log, control):
        offer = _offer(client, log)
        assert client.post(PATH, json={**offer, **changes}).status_code in (400, 409)
        assert client.get(PATH).json() == {"state": "idle"}
        assert not log.lookups and not log.checks


@pytest.mark.parametrize("name,bad", [
    ("DEVICE_ID", "wrong"), ("CHAT_ID", "0"), ("CHAT_ID", "-1"), ("CHAT_ID", "@public"),
    ("CHAT_ID", " 42"), ("CHAT_ID", "0042"), ("BOT_ID", "\uff10"), ("BOT_ID", str(2**52)),
])
def test_invalid_operator_mapping_is_inert(workspace, monkeypatch, name, bad):
    with _ready(workspace, monkeypatch) as (client, log, control):
        monkeypatch.setenv("MILE201_TELEGRAM_" + name, bad)
        assert not _caps(client) and client.get(PATH).status_code == 404
        assert not log.lookups


def test_offer_expiry_substitution_and_changed_agent(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        previous = _offer(client, log)
        current = _offer(client, log)
        assert current["offer"] != previous["offer"]
        assert client.post(PATH, json=previous).status_code == 409
        with monkeypatch.context() as later:
            later.setattr(notice, "_now", lambda: time.monotonic() + 121)
            assert client.post(PATH, json=current).status_code == 409
        current = _offer(client, log)
        assert _setup(client, log.owner, log.agent).status_code == 200
        assert client.post(PATH, json=current).status_code == 409
        assert client.get(PATH).json()["state"] == "idle"
        assert not log.lookups


@pytest.mark.parametrize("reason", ["paused", "target", "credential", "logoff", "expiry", "closed", "profile"])
def test_changed_choice_before_delivery_never_sends(workspace, monkeypatch, reason):
    with _ready(workspace, monkeypatch) as (client, log, control):
        _allow(client, log)
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"
        if reason == "paused":
            assert client.put(TRIGGERS + "/" + BRIEFING, json={
                "expected_version": 1, "changes": {"enabled": False}}).status_code == 200
        elif reason == "target":
            monkeypatch.setenv("MILE201_TELEGRAM_CHAT_ID", "43")
        elif reason == "credential":
            monkeypatch.setattr(notice, "_keyring", lambda: None)
        elif reason == "logoff":
            assert client.post("/api/device-auth/logout").status_code == 204
        elif reason == "expiry":
            monkeypatch.setattr(notice, "_now", lambda: time.monotonic() + 7 * 86400 + 1)
        elif reason == "closed":
            control.close()
        else:
            assert _setup(client, log.owner, log.agent).status_code == 200
        control.advance()
        assert not log.lookups and not log.checks and not log.deliveries


def test_revoke_while_connecting_and_no_replay(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        waiting, proceed = threading.Event(), threading.Event()

        def during_connect():
            waiting.set()
            proceed.wait(4)

        log.during_connect = during_connect
        tag = _allow(client, log)
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"
        try:
            control.advance()
            assert waiting.wait(2)
            assert _cancel(client, tag).json()["state"] == "revoked"
        finally:
            proceed.set()
        for _ in range(100):
            if log.closes:
                break
            time.sleep(0.01)
        assert log.closes == 1
        assert _drive(client, "revoked")["id"] == tag
        assert not log.deliveries


def test_no_retroactive_delivery_or_immediate_sending(workspace, monkeypatch):
    with _ready(workspace, monkeypatch, text="HANG") as (client, log, control):
        _round(client, seconds=901)
        task = _tasks(client)[0]
        _allow(client, log)
        log.release.set()
        assert _ended(client, task["id"])["status"] == "review"
        assert _drive(client, "waiting")
        assert not log.deliveries and not log.lookups

def test_temporary_model_failure_does_not_notify_before_terminal_outcome(workspace, monkeypatch):
    with _ready(workspace, monkeypatch, text="DEAD") as (client, log, control):
        _allow(client, log, "error")
        _round(client, seconds=901)
        for _ in range(160):
            task = _tasks(client)[0]
            if log.calls and task["status"] == "open":
                break
            time.sleep(0.02)
        assert log.calls and task["status"] == "open"
        assert _drive(client, "waiting")
        assert not log.lookups


def test_change_between_token_lookup_and_connect_stops_before_transport(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        _allow(client, log, "due")
        log.before_get = lambda: monkeypatch.setenv("MILE201_TELEGRAM_BOT_ID", "502")
        _round(client, seconds=901)
        control.advance()
        for _ in range(120):
            if log.closes:
                break
            time.sleep(0.02)
        assert log.closes == 1 and len(log.lookups) == 1
        assert not log.checks and not log.deliveries


def test_wrong_owner_and_ignored_consent_fields(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        peer = device_headers(client)
        foreign = client.get("/api/device-auth/me", headers=peer).json()["id"]
        payload = {**log.change, "action": "preview", "event": "due", "language": "en"}
        monkeypatch.setenv("MILE201_TELEGRAM_DEVICE_ID", foreign)
        assert client.post(PATH, json=payload, headers=peer).status_code == 409
        monkeypatch.setenv("MILE201_TELEGRAM_DEVICE_ID", log.device)
        assert client.post(PATH + "?event=error", json=payload).status_code == 400
        assert client.post(PATH, content=b"{}").status_code == 400
        for raw in (b'{"confirm":false,"confirm":true}', b'{"confirm":true}', b" " * 2049, b"[]"):
            assert client.post(PATH, content=raw, headers={"Content-Type": "application/json"}).status_code == 400
        assert not log.lookups


def test_only_one_approval_when_requests_race(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        offer = _offer(client, log)
        with ThreadPoolExecutor(max_workers=5) as pool:
            codes = list(pool.map(lambda _: client.post(PATH, json=offer).status_code, range(5)))
        assert sorted(codes) == [200, 409, 409, 409, 409]
        assert not log.lookups

def test_loaded_telegram_connector_uses_only_the_approved_fixed_message(workspace, monkeypatch):
    import io
    import json
    import urllib.error
    import urllib.request

    api = pytest.importorskip("connectors.telegram_connector")
    if not hasattr(api.TelegramConnector, "send_private_notice"):
        pytest.skip("Optional private status delivery is not installed")
    seen = []

    def reply(request, timeout):
        assert timeout == 15
        method = request.full_url.rsplit("/", 1)[-1]
        assert request.full_url == "https://api.telegram.org/botsynthetic-only/" + method
        seen.append((method, json.loads(request.data) if request.data else None))
        result = {"id": 501, "is_bot": True, "first_name": "Test"}
        if method == "sendMessage":
            result = {"message_id": 1, "date": 123, "chat": {"id": 42, "type": "private"}, "from": result}
        return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())

    transport = SimpleNamespace(Request=urllib.request.Request, urlopen=reply)
    monkeypatch.setattr(api, "urllib", SimpleNamespace(request=transport, error=urllib.error))
    with _ready(workspace, monkeypatch, installed=True) as (client, log, control):
        assert _caps(client) == ["GET", "POST"]
        _allow(client, log, "result", "de")
        assert not seen
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"
        assert _drive(client, "sent")
        assert seen == [
            ("getMe", None),
            ("sendMessage", {"chat_id": "42", "text": "Ein geplanter Lauf ist abgeschlossen. Prüfe das Ergebnis in mile201."}),
        ]
        assert len(log.lookups) == 1

@pytest.mark.parametrize("event", ["result", "error", "due"])
def test_operator_can_preview_only_the_fixed_messages_before_approval(workspace, monkeypatch, event):
    with _ready(workspace, monkeypatch) as (client, log, control):
        choice = {**log.change, "action": "preview", "event": event, "language": "en"}
        preview = client.post(PATH, json=choice).json()
        expected = ["completed", "error"] if event == "result" else [event]
        assert preview["messages"] == [notice.MESSAGES["en"][item] for item in expected]
        assert not log.lookups
        reply = client.post(PATH, json={**choice, "action": "allow", "offer": preview["offer"], "confirm": True})
        assert reply.status_code == 200 and reply.json()["messages"] == preview["messages"]
        assert client.get(PATH).json() == reply.json()
        assert "expires_at" in reply.json() and "offer" not in reply.json()


def test_manual_stop_is_not_a_failure_notice(workspace, monkeypatch):
    from test_routines import BLUEPRINTS, _model_busy

    with _ready(workspace, monkeypatch, text="HANG") as (client, log, control):
        _allow(client, log, "error")
        _round(client, seconds=901)
        _model_busy(log.calls, 1)
        listed, = client.get("/api/system/core-agents").json()["agents"]
        assert client.post(f"{BLUEPRINTS}/{log.agent}/runs/{listed['last_run']['generation']}/stop").status_code == 200
        log.release.set()
        assert _drive(client, "skipped")
        assert not log.lookups


def test_approval_is_specific_to_one_job_time(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        _allow(client, log, "due")
        _round(client, seconds=1810)
        _round(client, seconds=1820)
        control.advance()
        assert not log.lookups
        view = client.get(PATH).json()
        assert view["state"] in {"changed", "skipped"}
        assert not log.deliveries


def test_replaced_device_during_prepare_must_not_supply_a_stale_target(workspace, monkeypatch):
    with _ready(workspace, monkeypatch) as (client, log, control):
        read = notice._keyring

        def delayed():
            monkeypatch.setenv("MILE201_TELEGRAM_DEVICE_ID", "0" * 32)
            return read()

        monkeypatch.setattr(notice, "_keyring", delayed)
        choice = {**log.change, "action": "preview", "event": "due", "language": "en"}
        view = client.post(PATH, json=choice)
        assert view.status_code in {404, 409}
        assert "target" not in view.text and "offer" not in view.text
        assert not log.lookups

@pytest.mark.parametrize("operation", ["preview", "allow"])
def test_elapsed_appointment_during_authorization(workspace, monkeypatch, operation):
    with _ready(workspace, monkeypatch) as (client, log, control):
        # The next run is less than one offer lifetime away.
        start = notice.datetime.now(notice.timezone.utc) + notice.timedelta(seconds=850)

        class NearDue(notice.datetime):
            @classmethod
            def now(cls, tz):
                return start

        monkeypatch.setattr(notice, "datetime", NearDue)
        choice = ({**log.change, "action": "preview", "event": "due", "language": "en"}
                  if operation == "preview" else _offer(client, log, "due", "en"))
        plan, current = control._plan, control._current
        resolving = []

        def observe(*args):
            result = plan(*args)
            resolving.append(notice._utc(result.due_at))
            return result

        def delayed(*args):
            if resolving:
                class Clock(notice.datetime):
                    @classmethod
                    def now(cls, tz):
                        return resolving[-1]
                monkeypatch.setattr(notice, "datetime", Clock)
            return current(*args)

        monkeypatch.setattr(control, "_plan", observe)
        monkeypatch.setattr(control, "_current", delayed)
        reply = client.post(PATH, json=choice)
        assert resolving and reply.status_code == 409
        assert control._grant is None and not log.lookups


def _reach_deadline(monkeypatch, grant, clock):
    if clock == "monotonic":
        monkeypatch.setattr(notice, "_now", lambda: grant.expires)
    else:
        class Clock(notice.datetime):
            @classmethod
            def now(cls, tz):
                return grant.expires_at
        monkeypatch.setattr(notice, "datetime", Clock)


@pytest.mark.parametrize("clock", ["wall", "monotonic"])
def test_elapsed_permission_while_reading_status(workspace, monkeypatch, clock):
    with _ready(workspace, monkeypatch) as (client, log, control):
        tag = _allow(client, log)
        original = control._versions

        def delayed(*args):
            result = original(*args)
            _reach_deadline(monkeypatch, control._grant, clock)
            return result

        monkeypatch.setattr(control, "_versions", delayed)
        view = client.get(PATH).json()
        assert view["id"] == tag and view["state"] == "expired"
        assert _cancel(client, tag).status_code == 409
        assert not log.lookups


@pytest.mark.parametrize("clock", ["wall", "monotonic"])
@pytest.mark.parametrize("step", ["_versions", "_event"])
@pytest.mark.parametrize("event", ["due", "result"])
def test_elapsed_permission_after_connect(workspace, monkeypatch, clock, step, event):
    with _ready(workspace, monkeypatch) as (client, log, control):
        _allow(client, log, event)
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"
        original, expired = getattr(control, step), []

        def delayed(*args):
            result = original(*args)
            if log.checks:
                expired.append(True)
                _reach_deadline(monkeypatch, control._grant, clock)
            return result

        monkeypatch.setattr(control, step, delayed)
        control.advance()
        control._worker.join(5)
        assert not control._worker.is_alive() and expired
        assert log.checks == [1] and log.closes == 1
        assert not log.deliveries
        assert client.get(PATH).json()["state"] == "expired"


@pytest.mark.parametrize("step", ["_versions", "_event"])
def test_elapsed_permission_before_secret_lookup(workspace, monkeypatch, step):
    with _ready(workspace, monkeypatch) as (client, log, control):
        _allow(client, log, "due")
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"
        original, expired = getattr(control, step), []

        def delayed(*args):
            result = original(*args)
            if control._grant.state == "preparing":
                expired.append(True)
                _reach_deadline(monkeypatch, control._grant, "wall")
            return result

        monkeypatch.setattr(control, step, delayed)
        control.advance()
        control._worker.join(5)
        assert not control._worker.is_alive() and expired
        assert not log.lookups and not log.checks and not log.deliveries
        assert client.get(PATH).json()["state"] == "expired"

@pytest.mark.parametrize("event", ["due", "completed"])
@pytest.mark.parametrize("field", [
    "device", "chat", "bot", "profile", "connector", "late_profile", "late_event", "unchanged",
])
def test_verify_choice_after_final_event_read(monkeypatch, event, field):
    current = SimpleNamespace(target=notice._Target("a" * 32, "42", "501"), version=1, enabled=True)
    env = SimpleNamespace(changing=threading.RLock(), runs=SimpleNamespace(holds_workspace=True),
                          scheduler=SimpleNamespace(module_reason=None))
    control = notice.RoutineNotices(env, lambda: [
        {"id": "connectors", "status": "available", "enabled": current.enabled},
    ], None)
    sent, connected = [], []
    now = notice.datetime.now(notice.timezone.utc)
    plan = notice._Plan(current.target, "system-blueprint-3", "briefing", 1, 1, 1,
                        "due" if event == "due" else "result", "de", now.isoformat())
    grant = notice._Grant(plan, "a" * 32, notice._now() + 30, now + notice.timedelta(seconds=30), state="preparing")
    control._grant = grant

    class Channel:
        def __init__(self, config, secret_adapter):
            pass

        def connect(self):
            connected.append(True)
            return True

        def send_private_notice(self, *args, **kwargs):
            sent.append(True)
            return True

        def disconnect(self):
            pass

    def delayed(item):
        if connected:
            if field == "profile":
                current.version += 1
            if field == "connector":
                current.enabled = False
            if field in {"device", "chat", "bot"}:
                changed = {**vars(plan.target), field: "9" if field != "device" else "b" * 32}
                current.target = notice._Target(**changed)
        return event

    monkeypatch.setattr(notice, "_keyring", lambda: object)
    monkeypatch.setattr(notice, "_target", lambda: current.target)
    monkeypatch.setattr(notice, "_provider", lambda registry: (SimpleNamespace, Channel))
    monkeypatch.setattr(control, "_versions", lambda *args: (current.version, 1))
    monkeypatch.setattr(control, "_event", delayed)
    env.runs.store = SimpleNamespace(transaction=lambda *, write: nullcontext())
    # These two changes only appear in the final, coordinated workspace read.
    monkeypatch.setattr(control, "_profile", lambda *args: (2 if field == "late_profile" else current.version, 1))
    monkeypatch.setattr(control, "_read_event", lambda *args: "skip" if field == "late_event" else event)
    control._deliver(grant, event)
    assert connected == [True]
    assert sent == ([True] if field == "unchanged" else [])
    assert grant.state == ("sent" if field == "unchanged" else "changed")

@pytest.mark.parametrize("operation", ["read", "revoke"])
def test_elapsed_permission_during_last_authentication(workspace, monkeypatch, operation):
    with _ready(workspace, monkeypatch) as (client, log, control):
        tag = _allow(client, log)
        authenticate, checks = notice.authenticate_device, []

        def delayed(*args):
            device = authenticate(*args)
            checks.append(True)
            if len(checks) == 2:
                _reach_deadline(monkeypatch, control._grant, "wall")
            return device

        monkeypatch.setattr(notice, "authenticate_device", delayed)
        if operation == "revoke":
            assert _cancel(client, tag).status_code == 409
        else:
            assert client.get(PATH).json()["state"] == "expired"
        assert len(checks) >= 2 and not log.lookups

@pytest.mark.parametrize("event", ["due", "result"])
@pytest.mark.parametrize("change", ["profile", "logoff", "unchanged"])
def test_check_appointment_again_after_module_read(workspace, monkeypatch, change, event):
    """Use a local appointment and the in-memory channel. No provider is contacted."""
    with _ready(workspace, monkeypatch) as (client, log, control):
        _allow(client, log, event)
        _round(client, seconds=901)
        assert _ended(client, _tasks(client)[0]["id"])["status"] == "review"
        modules = control.modules
        reading, resume = threading.Event(), threading.Event()
        reads = []

        def snapshot():
            rows = modules()
            if log.checks:
                reads.append(True)
                if len(reads) == 3:
                    reading.set()
                    assert resume.wait(10)
            return rows

        monkeypatch.setattr(control, "modules", snapshot)
        control.advance()
        try:
            assert reading.wait(5) and not log.deliveries
            assert control._grant.state == "preparing"
            if change == "profile":
                assert _setup(client, log.owner, log.agent).status_code == 200
            if change == "logoff":
                assert client.post("/api/device-auth/logout").status_code == 204
        finally:
            resume.set()
            control._worker.join(5)
        assert not control._worker.is_alive() and log.closes == 1
        assert len(log.deliveries) == int(change == "unchanged")
        assert control._grant.state == ("sent" if change == "unchanged" else "changed")
