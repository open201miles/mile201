"""The foreground bridge uses synthetic identities and an in-memory Telegram transport."""

import json
from dataclasses import dataclass
from types import SimpleNamespace

import httpx
import pytest

from mile201 import telegram_service as service
from mile201.cli import main

DEVICE = "d" * 32
CONFIG = {
    "port": 18721, "device_id": DEVICE, "bot_id": 123, "owner": "17",
    "permissions": ["chat", "create_task", "list_tasks"], "slot": "buddha_chat",
}


@dataclass
class Update:
    update_id: int
    text: str | None
    sent_at: int | None = 1700000000
    message_id: int | None = 55


class Inbox:
    active = True

    def __init__(self):
        self.items = []
        self.answers = []
        self.visits = []
        self.acked = []
        self.confirm = True

    def receive(self):
        return self.items.pop(0) if self.items else None

    def typing(self, item):
        self.visits.append(item.update_id)
        return True

    def reply(self, item, text):
        self.answers.append((item.update_id, text))
        return self.confirm

    def acknowledge(self, item):
        self.acked.append(item.update_id)


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps(CONFIG), encoding="utf-8")
    tmp_path.chmod(0o700)
    receipt = SimpleNamespace(
        cfg=cfg, directory=tmp_path, inbox=Inbox(), requests=[], sent=[], device=DEVICE, connected=[],
        result=None, answer="Guten Morgen", before_reply=None, offline=False,
    )

    def host(request):
        assert request.url.host == "127.0.0.1" and request.url.port == CONFIG["port"]
        assert request.headers["authorization"] == "Bearer m201d_" + "a" * 43
        path = request.url.path
        if path == "/api/device-auth/me":
            return httpx.Response(200, json={"id": receipt.device})
        body = json.loads(request.content) if request.content else None
        receipt.requests.append((request.method, path, body or dict(request.url.params)))
        if receipt.result:
            return receipt.result
        if path == "/api/chat-control/chat":
            if receipt.before_reply:
                receipt.before_reply()
            return httpx.Response(200, json={"ok": True, "chat_id": body["chat_id"], "answer": receipt.answer})
        assert path == "/api/tasks"
        if request.method == "POST":
            receipt.sent.append(body)
            if receipt.offline:
                raise httpx.ReadTimeout("opaque failure")
            return httpx.Response(201, json={"ok": True, "task": {"id": 95, "title": body["title"].strip()}})
        state = request.url.params["status"]
        return httpx.Response(200, json={"ok": True, "tasks": [
            {"id": 333 + i, "title": f"Ferien {i}", "status": state, "description": "INTERNAL"}
            for i in range(7)
        ]})

    def connect(settings):
        receipt.connected.append(True)
        return receipt.inbox

    monkeypatch.setenv("MILE201_BRIDGE_DEVICE_TOKEN", "m201d_" + "a" * 43)
    monkeypatch.setenv("MILE201_BRIDGE_BOT_TOKEN", "test-bot")
    monkeypatch.setattr(service, "_connect", connect)
    monkeypatch.setattr(service, "_transport", lambda: httpx.MockTransport(host))
    monkeypatch.setattr(service, "_provider", lambda: None)
    return receipt


def invoke(env, action="run", *extra):
    return main(["telegram", action, "--directory", str(env.directory), *(["--once"] if action == "run" else []), *extra])


def deliver(env, number, text):
    env.inbox.items.append(Update(number, text))
    return invoke(env)


def test_cli_check_only_checks_the_local_device(env, capsys):
    assert invoke(env, "check") == 0
    out = capsys.readouterr()
    assert "local" in out.out and not env.connected and not env.requests
    assert "test-bot" not in repr(out) and DEVICE not in repr(out)
    assert sorted(p.name for p in env.directory.iterdir()) == ["settings.json"]


@pytest.mark.parametrize("changes", [
    {"owner": "-17"}, {"owner": 17}, {"device_id": "not-a-device"}, {"bot_id": True},
    {"bot_id": 0}, {"bot_id": 2**52}, {"port": "8080"}, {"port": 65536},
    {"permissions": []}, {"permissions": ["chat", "chat"]}, {"permissions": ["send"]},
    {"permissions": "chat"}, {"slot": "buddha_connector"}, {"slot": "module-role-1-v0"},
    {"token": "sensitive"}, {"url": "https://example.invalid/"},
])
def test_config_errors_do_not_start_a_connection(env, changes, capsys):
    env.cfg.write_text(json.dumps({**CONFIG, **changes}), encoding="utf-8")
    assert invoke(env) != 0
    assert not env.connected and not env.requests
    assert "sensitive" not in repr(capsys.readouterr())


def test_duplicate_settings_block_access(env):
    env.cfg.write_text('{"port": 13, ' + json.dumps(CONFIG)[1:], encoding="utf-8")
    assert invoke(env) != 0 and not env.connected


def test_wrong_or_missing_credentials_never_start_polling(env, monkeypatch, capsys):
    env.device = "f" * 32
    assert invoke(env) != 0
    env.device = DEVICE
    monkeypatch.delenv("MILE201_BRIDGE_DEVICE_TOKEN")
    assert invoke(env) != 0
    monkeypatch.setenv("MILE201_BRIDGE_DEVICE_TOKEN", "not-an-id")
    assert invoke(env) != 0
    assert not env.connected and not env.requests
    assert "not-an-id" not in repr(capsys.readouterr())


def test_supported_help_unknown_commands_and_foreign_updates_do_not_reach_the_host(env):
    for number, text in enumerate([None, "/start", "/hilfe", "/anything", "/aufgabe", "/aufgabe@other lesson"], 1):
        assert deliver(env, number, text) == 0
    assert env.inbox.acked == [1, 2, 3, 4, 5, 6]
    assert len(env.inbox.answers) == 5
    assert all("/aufgabe" in text for _, text in env.inbox.answers)
    assert not env.requests


def test_one_confirmed_owner_request_maps_to_one_shared_task(env):
    title = "Frühstück vorbereiten"
    text = title + "\nmit Kaffee"
    assert deliver(env, 1, "/aufgabe " + text) == 0
    assert env.sent == [{"title": title, "description": text}]
    assert "95" in env.inbox.answers[-1][1]
    assert env.inbox.acked == [1]
    # The caller completed the send, but a crash preceded the next poll.
    assert deliver(env, 1, "/aufgabe " + text) == 0
    assert env.inbox.acked == [1, 1]
    assert len(env.sent) == len(env.inbox.answers) == 1
    assert deliver(env, 2, "/aufgabe " + "Z" * 175) == 0
    assert env.sent[-1] == {"title": "Z" * 160, "description": "Z" * 175}
    assert deliver(env, 3, "/aufgabe Einkauf") == 0
    assert env.sent[-1] == {"title": "Einkauf", "description": ""}


def test_listing_shares_only_limited_titles_and_explicit_states(env):
    assert deliver(env, 17, "/aufgaben") == 0
    assert [(r[0], r[1], r[2]["status"]) for r in env.requests] == [
        ("GET", "/api/tasks", state) for state in ("in_progress", "review", "open")
    ]
    text = env.inbox.answers[-1][1]
    assert text.count("Ferien") == 15 and "INTERNAL" not in text


@pytest.mark.parametrize("slot", ["buddha_chat", "module-role-3-v2"])
def test_restart_reuses_exact_slot_and_new_starts_a_separate_chat(env, slot):
    env.cfg.write_text(json.dumps({**CONFIG, "slot": slot}), encoding="utf-8")
    assert deliver(env, 1, "Guten Morgen") == 0
    assert deliver(env, 2, "Noch da?") == 0
    assert deliver(env, 3, "/neu") == 0
    assert deliver(env, 4, "Noch da?") == 0
    assert [r[:2] for r in env.requests] == [("POST", "/api/chat-control/chat")] * 3
    chats = [r[2]["chat_id"] for r in env.requests]
    assert all(c.startswith("slot:" + slot + ":") for c in chats)
    assert chats[0] == chats[1] != chats[2]
    assert env.inbox.visits == [1, 2, 4]


@pytest.mark.parametrize(("permission", "text"), [
    ("list_tasks", "/aufgaben"), ("create_task", "/aufgabe einkaufen"), ("chat", "Hallo"), ("chat", "/neu"),
])
def test_permissions_are_independent(env, permission, text):
    cfg = {**CONFIG, "permissions": [p for p in CONFIG["permissions"] if p != permission]}
    env.cfg.write_text(json.dumps(cfg), encoding="utf-8")
    assert deliver(env, 5, text) == 0
    assert not env.requests and "freigegeben" in env.inbox.answers[-1][1]


def test_empty_poll_and_plain_reply_parts(env):
    assert invoke(env) == 0 and not env.inbox.acked
    env.answer = ("Hallo🌏 * " * 1200) + "Ende"
    assert deliver(env, 11, "begin") == 0
    parts = [part for _, part in env.inbox.answers]
    assert len(parts) >= 3 and "".join(parts) == env.answer
    assert all(0 < len(s.encode("utf-16-le")) // 2 <= 4096 for s in parts)


def test_lost_task_response_requires_local_reconciliation_and_no_replay(env, capsys):
    env.offline = True
    assert deliver(env, 24, "/aufgabe Geheime Aufgabe") != 0
    assert not env.inbox.acked and not env.inbox.answers and len(env.sent) == 1
    env.offline = False
    env.inbox.items.append(Update(24, "/aufgabe Geheime Aufgabe"))
    assert invoke(env) != 0 and len(env.connected) == 1
    assert invoke(env, "status") == 0
    output = capsys.readouterr()
    assert "Geheime" not in repr(output) and "opaque" not in repr(output)
    state = json.loads(output.out.splitlines()[-1])
    assert state["state"] == "pending" and state["action"] == "create_task"
    assert invoke(env, "resolve", "--receipt", "b" * 32) != 0
    assert invoke(env, "resolve", "--receipt", state["receipt"]) == 0
    assert invoke(env, "resolve", "--receipt", state["receipt"]) != 0
    assert invoke(env) == 0 and env.inbox.acked == [24]
    assert not env.inbox.answers and len(env.sent) == 1
    assert all(b"Geheime" not in p.read_bytes() for p in env.directory.iterdir())


def test_uncertain_reply_stops_before_ack_and_duplicate_send(env):
    env.inbox.confirm = False
    assert deliver(env, 501, "Geheim") != 0
    assert not env.inbox.acked
    assert invoke(env) != 0
    assert env.inbox.answers == [(501, "Guten Morgen")]
    assert len(env.requests) == 1


@pytest.mark.parametrize("reason", ["revoked", "changed", "disconnected"])
def test_recheck_pins_and_grants_after_host_request(env, reason):
    def before():
        if reason == "revoked":
            env.device = "f" * 32
        if reason == "changed":
            env.cfg.write_text(json.dumps({**CONFIG, "permissions": ["list_tasks"]}), encoding="utf-8")
        if reason == "disconnected":
            env.inbox.active = False
    env.before_reply = before
    assert deliver(env, 34, "Test") != 0
    assert len(env.requests) == 1
    assert not env.inbox.answers and not env.inbox.acked


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"ok": True, "answer": "wrong", "chat_id": "another"}),
    httpx.Response(307, headers={"Location": "https://example.invalid/"}),
    httpx.Response(200, content=b"not JSON"), httpx.Response(503, json={"detail": "private"}),
])
def test_host_error_is_local_and_no_provider_detail_escapes(env, response, capsys):
    env.result = response
    assert deliver(env, 18, "hello") != 0
    assert not env.inbox.acked and not env.inbox.answers
    assert "private" not in repr(capsys.readouterr())


def test_receipt_is_bound_to_the_same_account(env):
    assert deliver(env, 1, "/start") == 0
    env.cfg.write_text(json.dumps({**CONFIG, "owner": "19"}), encoding="utf-8")
    assert invoke(env) != 0 and len(env.connected) == 1


def test_two_processes_cannot_consume_the_same_state(env):
    with service._exclusive(env.directory):
        assert invoke(env) != 0
        assert not env.connected


def test_one_shot_restart_advances_past_the_previous_delivery(env):
    assert deliver(env, 41, "/aufgabe Erstes") == 0
    env.inbox.items.extend([Update(41, "/aufgabe Erstes"), Update(42, "/aufgabe Zweites"), Update(43, "Noch nicht")])
    assert invoke(env) == 0
    assert [item["title"] for item in env.sent] == ["Erstes", "Zweites"]
    assert env.inbox.acked == [41, 41, 42]
    assert [item.update_id for item in env.inbox.items] == [43]


def test_empty_second_part_does_not_turn_confirmed_text_into_a_failed_send(env):
    env.answer = ("A" * 3900) + (" " * 3900) + "B"
    assert deliver(env, 49, "hallo") == 0
    assert all(text.strip() for _, text in env.inbox.answers)
    assert env.inbox.acked == [49]


def test_status_is_distinct_from_no_receipt_and_from_valid_configuration(env, capsys):
    assert invoke(env, "status") == 0
    assert json.loads(capsys.readouterr().out) == {"state": "not_started"}
    assert not env.connected and not env.requests
    assert invoke(env) == 0
    assert invoke(env, "status") == 0
    assert json.loads(capsys.readouterr().out) == {"state": "clear"}


def test_incomplete_receipt_cannot_be_mistaken_for_a_new_consumer(env):
    (env.directory / "telegram-receipt.sqlite3").write_bytes(b"")
    assert invoke(env) != 0
    assert not env.connected


def test_bad_result_from_shared_task_never_leaves_the_device(env):
    env.result = httpx.Response(201, json={"ok": True, "task": {"id": 15, "title": "Another task"}})
    assert deliver(env, 54, "/aufgabe Erste Aufgabe") != 0
    assert not env.inbox.acked and not env.inbox.answers


def test_missing_bot_is_not_a_valid_local_configuration(env, monkeypatch):
    monkeypatch.delenv("MILE201_BRIDGE_BOT_TOKEN")
    assert invoke(env, "check") != 0
    assert not env.connected and not env.requests


def test_settings_changed_inside_a_long_poll_block_host_work(env):
    def received():
        env.cfg.write_text(json.dumps({**CONFIG, "permissions": ["chat"]}), encoding="utf-8")
        return Update(57, "/aufgabe unzulässig")
    env.inbox.receive = received
    assert invoke(env) != 0
    assert not env.inbox.acked and not env.requests and not env.inbox.answers


@pytest.mark.parametrize(("detail", "expected"), [
    ("Einkauf  \nMilch", "Einkauf"),
    ("Erledigen\t\r\nZweite Zeile", "Erledigen"),
    ("A" * 159 + " B", "A" * 159),
])
def test_normalized_first_line_matches_the_created_task(env, detail, expected):
    assert deliver(env, 51, "/aufgabe " + detail) == 0
    assert env.inbox.acked == [51]
    assert len(env.sent) == 1
    assert env.sent[0] == {"title": expected, "description": detail}
    assert "95" in env.inbox.answers[-1][1]
    assert deliver(env, 52, "/aufgabe Weiter") == 0
    assert len(env.sent) == 2 and env.inbox.acked == [51, 52]


@pytest.fixture
def managed(env, monkeypatch):
    cfg = dict(CONFIG, slot="telegram_inbox", permissions=["chat"])
    env.cfg.write_text(json.dumps(cfg), encoding="utf-8")
    binding = service.Settings.load(env.directory).binding
    chosen = {
        "fingerprint": "a" * 64, "agent_id": "system-blueprint-2", "chat_slot_id": "module-role-2-v3",
        "role_version": 3, "profile_version": 1, "name": "Robin",
    }
    env.view = {
        "schema": "mile201.telegram-assignment.v1", "state": "assigned", "generation": "f" * 32,
        "choices": [chosen], "selected": chosen["fingerprint"], "target_verified": True,
        "assigned_at": 1699999999,
    }
    env.echo = True

    def host(request):
        path = request.url.path
        if path == "/api/device-auth/me":
            return httpx.Response(200, json={"id": DEVICE})
        assert request.headers["X-Mile201-Telegram-Binding"] == binding
        if path == "/api/slots":
            return httpx.Response(200, json={"ok": True, "telegram": env.view})
        assert path == "/api/chat-control/chat"
        body = json.loads(request.content)
        env.requests.append(body)
        result = {"ok": True, "chat_id": body["chat_id"], "answer": env.answer}
        if env.echo:
            result["interface_assignment"] = env.view["generation"]
        if env.before_reply:
            env.before_reply()
        return httpx.Response(200, json=result)

    monkeypatch.setattr(service, "_transport", lambda: httpx.MockTransport(host))
    return env


@pytest.mark.parametrize("state", ["unassigned", "paused", "unavailable"])
def test_managed_idle_never_contacts_telegram(managed, state, capsys, monkeypatch):
    managed.view.update(state=state, selected=None)
    monkeypatch.delenv("MILE201_BRIDGE_BOT_TOKEN")
    for action in ("check", "run"):
        assert invoke(managed, action) == 0
        assert json.loads(capsys.readouterr().out) == {"state": state, "telegram_contacted": False}
    assert not managed.connected and not managed.requests
    assert not (managed.directory / "telegram-receipt.sqlite3").exists()


@pytest.mark.parametrize("fault", ["wrong_device_target", "duplicate", "default", "missing", "legacy", "unknown"])
def test_managed_assignment_must_match_local_configuration(managed, fault):
    if fault == "wrong_device_target":
        managed.view["target_verified"] = False
    elif fault == "duplicate":
        managed.view["choices"] *= 2
    elif fault == "default":
        managed.view["choices"][0]["chat_slot_id"] = "buddha_chat"
    elif fault == "missing":
        managed.view["selected"] = None
    elif fault == "legacy":
        managed.view = None
    else:
        managed.view["schema"] = "other"
    assert invoke(managed) != 0
    assert not managed.connected and not managed.requests


def test_managed_role_isolation_across_restart_new_conversation_and_reselection(managed):
    for i, text in enumerate(["First", "Second", "/neu", "Third"], 1):
        assert deliver(managed, i, text) == 0
    managed.view["generation"] = "b" * 32
    assert deliver(managed, 5, "Fourth") == 0
    assert deliver(managed, 6, "/aufgabe hidden") == 0
    assert len(managed.requests) == 4 and len(managed.inbox.answers) == 6
    first, second, third, fourth = managed.requests
    assert first["chat_id"] == second["chat_id"]
    assert len({first["chat_id"], third["chat_id"], fourth["chat_id"]}) == 3
    assert all(x["chat_id"].startswith("slot:module-role-2-v3:") for x in managed.requests)
    assert first["interface_assignment"] == "f" * 32 and fourth["interface_assignment"] == "b" * 32
    assert not managed.sent


@pytest.mark.parametrize("stage", ["receive", "answer", "missing_confirmation"])
def test_managed_change_in_flight_never_relays_to_a_different_profile(managed, stage, capsys):
    def reassign():
        managed.view["generation"] = "b" * 32

    if stage == "receive":
        take = managed.inbox.receive
        def changed():
            reassign()
            return take()
        managed.inbox.receive = changed
    elif stage == "answer":
        managed.before_reply = reassign
    else:
        managed.echo = False
    assert deliver(managed, 1, "Private") != 0
    assert not managed.inbox.answers and not managed.inbox.acked
    if stage == "receive":
        assert not managed.inbox.visits and not managed.requests
    capsys.readouterr()
    assert invoke(managed, "status") == 0
    assert json.loads(capsys.readouterr().out)["state"] == "pending"
    assert invoke(managed) != 0 and len(managed.connected) == 1


@pytest.mark.parametrize("stamp", [1699999997, 1699999999, None, False, 2**45])
def test_managed_delivery_with_uncertain_time_needs_local_review(managed, stamp, capsys):
    managed.inbox.items.append(Update(71, "Waiting before the switch", sent_at=stamp))
    assert invoke(managed) != 0
    assert not managed.requests and not managed.inbox.answers and not managed.inbox.visits
    assert not managed.inbox.acked
    capsys.readouterr()
    assert invoke(managed, "status") == 0
    pending = json.loads(capsys.readouterr().out)
    assert pending["state"] == "pending" and pending["action"] == "assignment_time"
    assert invoke(managed) != 0 and len(managed.connected) == 1
    assert invoke(managed, "resolve", "--receipt", pending["receipt"]) == 0
    assert not managed.requests and not managed.inbox.answers and not managed.inbox.acked
    managed.inbox.items.append(Update(71, "Waiting before the switch", sent_at=stamp))
    assert deliver(managed, 72, "New") == 0
    assert managed.inbox.acked == [71, 72] and managed.inbox.visits == [72]
    assert [r["prompt"] for r in managed.requests] == ["New"]


@pytest.mark.parametrize("stamp", [0, None, True, "1699999999", 2**45])
def test_managed_host_without_a_valid_assignment_time_must_stay_local(managed, stamp):
    managed.view["assigned_at"] = stamp
    assert invoke(managed) != 0
    assert not managed.connected and not managed.requests


def test_managed_ignored_update_needs_no_message_timestamp(managed):
    managed.inbox.items.append(Update(73, None, sent_at=None))
    assert invoke(managed) == 0
    assert managed.inbox.acked == [73] and not managed.requests and not managed.inbox.answers


def test_reassigned_inbox_holds_back_a_message_for_the_previous_role(managed, capsys):
    assert deliver(managed, 74, "Accepted by first role") == 0
    managed.view.update(generation="b" * 32, assigned_at=1700000010)
    managed.inbox.items.append(Update(75, "Earlier", sent_at=1700000009))
    assert invoke(managed) != 0
    assert managed.inbox.acked == [74] and managed.inbox.visits == [74]
    assert len(managed.requests) == len(managed.inbox.answers) == 1
    capsys.readouterr()
    assert invoke(managed, "status") == 0
    assert json.loads(capsys.readouterr().out)["action"] == "assignment_time"
