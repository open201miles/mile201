"""Foreground, opt-in adapter from a dedicated Telegram inbox to a paired loopback device."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

from mile201.blueprints import ROLE_SLOT
from mile201.device_auth import TOKEN_PATTERN
from mile201.telegram_assignment import HEADER
from mile201.telegram_receipt import MANAGED_SLOT, Settings, journal, local_status, unique_fields
from mile201.telegram_receipt import exclusive as _exclusive

_HELP = (
    "Text startet einen privaten Chat. /neu beginnt ein neues Gespräch.\n"
    "/aufgabe Titel legt eine gemeinsame Aufgabe an. /aufgaben zeigt bis zu 15 Titel.\n"
    "Es gelten die örtlichen Freigaben."
)
_LABELS = {"in_progress": "in Arbeit", "review": "in Prüfung", "open": "offen"}


def _provider():
    from connectors import ConnectorConfig
    from connectors.telegram_connector import TelegramConnector

    if not callable(getattr(TelegramConnector, "private_inbox", None)):
        raise RuntimeError("unsupported_inbox")
    return ConnectorConfig, TelegramConnector


def _connect(settings: Settings):
    config, connector = _provider()
    client = connector(config(
        name="mile201", connector_type="telegram",
        auth_config={"bot_token": os.environ["MILE201_BRIDGE_BOT_TOKEN"]},
        options={"owner_chat_id": settings.owner},
    ))
    if not client.connect():
        raise RuntimeError("unavailable_bot")
    return client.private_inbox(owner=settings.owner, expected_bot_id=settings.bot_id)


def _transport():
    return httpx.HTTPTransport(trust_env=False, retries=0)


class Host:
    def __init__(self, client: httpx.Client, settings: Settings):
        self.client = client
        self.settings = settings
        self.assigned = None
        self.target = {HEADER: settings.binding} if settings.slot == MANAGED_SLOT else {}

    def request(self, method, path, *, status=200, **options):
        response = self.client.request(method, path, **options)
        if response.status_code != status:
            raise RuntimeError("host_unavailable")
        data = json.loads(response.content, object_pairs_hook=unique_fields)
        if not isinstance(data, dict) or (path != "/api/device-auth/me" and data.get("ok") is not True):
            raise RuntimeError("unexpected_receipt")
        return data

    def confirm(self):
        if Settings.load(self.settings.directory) != self.settings:
            raise RuntimeError("settings_changed")
        if self.request("GET", "/api/device-auth/me").get("id") != self.settings.device_id:
            raise RuntimeError("different_device")
        if not self.target:
            return None
        view = self.request("GET", "/api/slots", headers=self.target).get("telegram")
        if (not isinstance(view, dict) or view.get("schema") != "mile201.telegram-assignment.v1"
                or view.get("target_verified") is not True):
            raise RuntimeError("unverified_interface")
        state = view.get("state")
        if state in ("paused", "unassigned", "unavailable") and self.assigned is None:
            return state
        selected = view.get("selected")
        generation = view.get("generation")
        if (state != "assigned" or not isinstance(selected, str) or not re.fullmatch("[0-9a-f]{64}", selected)
                or not isinstance(generation, str) or not re.fullmatch("[0-9a-f]{32}", generation)):
            raise RuntimeError("inactive_interface")
        card, = [item for item in view["choices"] if item["fingerprint"] == selected]
        slot = card["chat_slot_id"]
        match = ROLE_SLOT.fullmatch(slot)
        if (not match or card["agent_id"] != f"system-blueprint-{match[1]}"
                or type(card["role_version"]) is not int or int(match[2]) != card["role_version"]):
            raise RuntimeError("unverified_role")
        assigned_at = view.get("assigned_at")
        if type(assigned_at) is not int or not 0 < assigned_at <= time.time():
            raise RuntimeError("unverified_assignment_time")
        current = (generation, slot, selected, assigned_at)
        if self.assigned is not None and current != self.assigned:
            raise RuntimeError("interface_changed")
        self.assigned = current
        return None

    def create(self, detail):
        title = detail.splitlines()[0][:160].strip()
        body = {"title": title, "description": detail if detail != title else ""}
        task = self.request("POST", "/api/tasks", status=201, json=body)["task"]
        if type(task["id"]) is not int or task["id"] < 1 or task["title"] != title:
            raise RuntimeError("unverified_task")
        return f"Aufgabe {task['id']} angelegt. {title}"

    def tasks(self):
        lines = []
        for state, label in _LABELS.items():
            self.confirm()
            items = self.request("GET", "/api/tasks", params={"status": state, "limit": 16})["tasks"]
            if not isinstance(items, list):
                raise RuntimeError("unverified_list")
            for task in items:
                if (type(task["id"]) is not int or task["id"] < 1 or task.get("status") != state
                        or not isinstance(task["title"], str)):
                    raise RuntimeError("unverified_task")
                if len(lines) == 15:
                    return "\n".join([*lines, "Weitere Aufgaben in mile201."])
                lines.append(f"{task['id']} · {label} · {' '.join(task['title'].split())[:80]}")
        return "\n".join(lines) or "Keine offenen Aufgaben."

    def answer(self, action, detail, chat):
        if action == "disabled":
            return "Diese Aktion ist für Telegram nicht freigegeben."
        if action == "help":
            return _HELP.split("\n")[0] if self.target else _HELP
        if action == "new_chat":
            return "Neues Gespräch begonnen."
        if action == "create_task":
            return self.create(detail)
        if action == "list_tasks":
            return self.tasks()
        if action != "chat":
            raise ValueError("unsupported_action")
        body = {"prompt": detail, "chat_id": chat}
        if self.target:
            if not self.assigned:
                raise RuntimeError("inactive_interface")
            generation, slot, _, _ = self.assigned
            # The journal owns the nonce. Reassigning even the same role opens a separate history.
            nonce = hashlib.sha256(f"{generation}:{chat}".encode()).hexdigest()[:32]
            body = {**body, "chat_id": f"slot:{slot}:{nonce}", "interface_assignment": generation}
        data = self.request("POST", "/api/chat-control/chat", headers=self.target, json=body, timeout=330)
        if self.target and data.get("interface_assignment") != generation:
            raise RuntimeError("assignment_unconfirmed")
        result = data["answer"]
        if not isinstance(result, str) or not result.strip() or data.get("chat_id") != body["chat_id"]:
            raise RuntimeError("unverified_chat")
        return result


def _select(text, rights):
    if text is None:
        return "skip", ""
    value = text.strip()
    command, _, rest = value.partition(" ")
    rest = rest.strip()
    if not value.startswith("/"):
        action, rest = "chat", value
    elif command == "/aufgabe" and rest:
        action = "create_task"
    elif value == "/aufgaben":
        action = "list_tasks"
    elif value == "/neu":
        action = "new_chat"
    else:
        return "help", ""
    required = "chat" if action == "new_chat" else action
    return (action, rest) if required in rights else ("disabled", "")


def _parts(text):
    # A non-BMP character can use two UTF-16 code units.
    start = used = 0
    for i, char in enumerate(text):
        size = 1 + (ord(char) > 65535)
        if used + size > 3900:
            yield text[start:i]
            start, used = i, 0
        used += size
    yield text[start:]


def _consume(host, inbox, receipt, *, allow_previous=True):
    host.confirm()
    item = inbox.receive()
    if item is None:
        return False
    if not host.target:
        host.confirm()
    if not inbox.active:
        raise RuntimeError("connection_changed")
    if item.update_id == receipt.current()["last_update"]:
        if host.target:
            host.confirm()
        # The previous consumer stopped between the durable result and the next poll.
        if not allow_previous:
            raise RuntimeError("update_did_not_advance")
        inbox.acknowledge(item)
        # With --once the second poll still has to transmit the confirmed offset.
        return _consume(host, inbox, receipt, allow_previous=False)
    action, detail = _select(item.text, host.settings.permissions)
    if host.target and action != "skip":
        # Telegram timestamps have second precision. Backlog, even from the same
        # second as a new choice, cannot safely be attributed to the new agent.
        stamp = item.sent_at
        if type(stamp) is not int or not host.assigned[3] < stamp <= time.time():
            receipt.begin(item.update_id, "assignment_time")
            raise RuntimeError("uncertain_assignment_time")
    chat, pending = receipt.begin(item.update_id, action)
    if host.target:
        # A change during receive leaves a durable pending item before any action or delivery.
        host.confirm()
    if action != "skip":
        if action == "chat":
            inbox.typing(item)
        host.confirm()
        if not inbox.active:
            raise RuntimeError("connection_changed")
        answer = host.answer(action, detail, chat)
        for part in _parts(answer):
            if not part.strip():
                continue
            host.confirm()
            if not inbox.active or not inbox.reply(item, part):
                raise RuntimeError("reply_unconfirmed")
    receipt.finish(pending)
    inbox.acknowledge(item)
    return True


def _run(settings, args):
    token = os.environ.get("MILE201_BRIDGE_DEVICE_TOKEN", "")
    bot_token = os.environ.get("MILE201_BRIDGE_BOT_TOKEN", "")
    if not TOKEN_PATTERN.fullmatch(token):
        raise ValueError("missing_configuration")
    with httpx.Client(
        base_url=f"http://127.0.0.1:{settings.port}", headers={"Authorization": "Bearer " + token},
        timeout=15, transport=_transport(), trust_env=False, follow_redirects=False,
    ) as client:
        host = Host(client, settings)
        idle = host.confirm()
        if idle:
            print(json.dumps({"state": idle, "telegram_contacted": False}))
            return 0
        _provider()
        if not bot_token.strip():
            raise ValueError("missing_configuration")
        if args.action == "check":
            print('{"state":"local_device_confirmed","telegram_contacted":false}')
            return 0
        with _exclusive(settings.directory), journal(settings, create=True) as receipt:
            if receipt.status()["state"] != "clear":
                raise RuntimeError("unresolved_update")
            if host.target:
                host.confirm()
            inbox = _connect(settings)
            while True:
                had_item = _consume(host, inbox, receipt)
                if args.once:
                    return 0
                if not had_item:
                    time.sleep(1)


def command(args) -> int:
    try:
        settings = Settings.load(Path(args.directory))
        if args.action == "status":
            print(json.dumps(local_status(settings)))
        elif args.action == "resolve":
            with _exclusive(settings.directory), journal(settings) as receipt:
                receipt.finish(args.receipt)
                print('{"state":"resolved_without_replay"}')
        else:
            return _run(settings, args)
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        # Never print provider responses, prompts, device identities or credentials.
        print("mile201 telegram: stopped. Check local settings, device, connector and delivery status.", file=sys.stderr)
        return 1


def add_commands(parent):
    parser = parent.add_parser("telegram", help="Operate a dedicated private Telegram inbox")
    actions = parser.add_subparsers(dest="action", required=True)
    for name, description in (
        ("check", "Check local settings, connector support and device without contacting Telegram"),
        ("status", "Show whether a delivery needs local review"),
        ("resolve", "After local review, acknowledge the pending receipt without replay"),
        ("run", "Use the configured private Telegram inbox in the foreground"),
    ):
        action = actions.add_parser(name, help=description)
        action.add_argument("--directory", required=True, help="Private operator directory with settings.json")
        if name == "run":
            action.add_argument("--once", action="store_true", help="Process at most one new update and exit")
        if name == "resolve":
            action.add_argument("--receipt", required=True, help="Pending receipt from status, inspected locally")
        action.set_defaults(func=command)
