"""An ephemeral, revocable Telegram notice for one future scheduled appointment."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from mile201.account_access import _keyring, _unique
from mile201.agent_runs import RETRY_DELAYS, TEMPORARY
from mile201.device_auth import authenticate_device, request_device_id

PATH = "/api/routines/notice"
OFFER_SECONDS = 120
WINDOW = 7 * 86400
ACTIVE = frozenset({"waiting", "preparing", "sending"})
MESSAGES = {
    "de": {"completed": "Ein geplanter Lauf ist abgeschlossen. Prüfe das Ergebnis in mile201.",
           "error": "Ein geplanter Lauf ist fehlgeschlagen. Prüfe den Status in mile201.",
           "due": "Ein geplanter Lauf ist fällig. Öffne mile201 für die Details."},
    "en": {"completed": "A scheduled run has finished. Check the result in mile201.",
           "error": "A scheduled run failed. Check the status in mile201.",
           "due": "A scheduled run is due. Open mile201 for details."},
}
_now = time.monotonic


@dataclass(frozen=True)
class _Target:
    device: str
    chat: str
    bot: str

    @property
    def key(self):
        identity = json.dumps([self.device, self.chat, self.bot], separators=(",", ":")).encode()
        return "org.open201miles.mile201.telegram." + hashlib.sha256(identity).hexdigest()


def _target():
    device, chat, bot = (os.environ.get("MILE201_TELEGRAM_" + k, "") for k in ("DEVICE_ID", "CHAT_ID", "BOT_ID"))
    if (re.fullmatch("[a-f0-9]{32}", device)
            and all(re.fullmatch("[1-9][0-9]{0,15}", x) and int(x) < 2**52 for x in (chat, bot))):
        return _Target(device, chat, bot)
    return None


def _provider(registry):
    package = registry.get_loaded_module("connectors")
    if getattr(package, "__name__", None) == "connectors":
        channel = importlib.import_module("connectors.telegram_connector").TelegramConnector
        if callable(getattr(channel, "send_private_notice", None)):
            return package.ConnectorConfig, channel
    return None


class _Token:
    def __init__(self, target, backend):
        self.target, self.backend = target, backend

    def get_secret(self, key: str) -> str:
        if key != "notice":
            return ""
        value = self.backend().get_password(self.target.key, self.target.bot)
        return value if isinstance(value, str) else ""


def _utc(stamp):
    result = datetime.fromisoformat(stamp)
    if result.tzinfo is None:
        raise ValueError("Missing timezone")
    return result.astimezone(timezone.utc)


def _check_choice(data):
    if not isinstance(data, dict):
        return False
    action = data.get("action")
    if action == "revoke":
        return set(data) == {"action", "id"} and re.fullmatch("[a-f0-9]{32}", data["id"])
    fields = {"action", "trigger_id", "revision", "agent_id", "event", "language"}
    if action == "allow":
        if data.get("confirm") is not True or not re.fullmatch("[a-f0-9]{32}", data.get("offer", "")):
            return False
        fields.update({"offer", "confirm"})
    return (action in ("preview", "allow") and set(data) == fields
            and isinstance(data["trigger_id"], str) and 0 < len(data["trigger_id"]) <= 160
            and data["trigger_id"].isprintable()
            and type(data["revision"]) is int and 0 < data["revision"] <= 2**53 - 1
            and re.fullmatch("system-blueprint-[1-9][0-9]{0,17}", data["agent_id"])
            and data["event"] in ("result", "error", "due") and data["language"] in MESSAGES)


async def _choice(request):
    try:
        if (request.query_params
                or request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"):
            raise ValueError
        raw = bytearray()
        async for part in request.stream():
            if len(part) + len(raw) > 2048:
                raise ValueError
            raw.extend(part)
        choice = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if not _check_choice(choice):
            raise ValueError
        return choice
    except (ValueError, KeyError, TypeError, RecursionError):
        raise HTTPException(400, "invalid_notice") from None


@dataclass(frozen=True)
class _Plan:
    target: _Target
    agent_id: str
    trigger_id: str
    revision: int
    profile_version: int
    blueprint_version: int
    event: str
    language: str
    due_at: str

    @property
    def agent(self):
        return int(self.agent_id.rsplit("-", 1)[1])

    def view(self):
        events = ("completed", "error") if self.event == "result" else (self.event,)
        return {"messages": [MESSAGES[self.language][name] for name in events],
                "trigger_id": self.trigger_id, "revision": self.revision, "agent_id": self.agent_id,
                "profile_version": self.profile_version, "blueprint_version": self.blueprint_version,
                "event": self.event, "language": self.language, "due_at": self.due_at,
                "target": {"chat_id": self.target.chat, "bot_id": self.target.bot}}


@dataclass
class _Grant:
    plan: _Plan
    id: str
    expires: float
    expires_at: datetime
    state: str = "waiting"
    occurrence: str | None = None
    task_id: int | None = None

    def elapsed(self):
        return _now() >= self.expires or datetime.now(timezone.utc) >= self.expires_at

    def view(self):
        return {**self.plan.view(), "id": self.id, "state": self.state, "expires_at": self.expires_at.isoformat()}


class RoutineNotices:
    """One in-memory grant per host. Use the same change lock as schedule edits and task creation."""

    def __init__(self, routines, modules, registry):
        self.routines = routines
        self.modules, self.registry = modules, registry
        self._closed = False
        self._offer = self._grant = self._worker = None

    def _current(self, target):
        return (not self._closed and self.routines.runs.holds_workspace
                and self.routines.scheduler.module_reason is None
                and any(row["id"] == "connectors" and row["enabled"] and row["status"] == "available"
                        for row in self.modules()) and _target() == target)

    def _available(self, device):
        try:
            target = _target()
            if target is None or target.device != device or not self._current(target):
                return None
            provider, backend = _provider(self.registry), _keyring()
            if backend and provider and self._current(target):
                return target, provider, backend
        except Exception:
            pass
        return None

    def capabilities(self, device):
        if not self._available(device):
            return []
        return [{"method": method, "path": PATH, "kind": kind, "available": True, "auth": "device-bearer"}
                for method, kind in (("GET", "read"), ("POST", "action"))]

    def _versions(self, target, agent, trigger_id, revision):
        trigger = self.routines.scheduler.active_trigger(trigger_id, agent)
        if not trigger or trigger["revision"] != revision:
            return None
        with self.routines.runs.store.transaction() as conn:
            return self._profile(conn, target, agent)

    @staticmethod
    def _profile(conn, target, agent):
        profile = conn.execute(
            """SELECT p.profile_version, p.blueprint_version FROM device_agent_profiles p
               JOIN device_blueprints b ON b.id=p.blueprint_id JOIN device_credentials d ON d.id=b.device_id
               WHERE b.id=? AND b.device_id=? AND b.deleted=0 AND d.revoked_at IS NULL""",
            (agent, target.device),
        ).fetchone()
        return (profile["profile_version"], profile["blueprint_version"]) if profile else None

    def _plan(self, target, choice):
        agent_id, trigger_id, revision = choice["agent_id"], choice["trigger_id"], choice["revision"]
        versions = self._versions(target, int(agent_id.rsplit("-", 1)[1]), trigger_id, revision)
        if versions is None:
            return None
        with self.routines.scheduler.store().read_connection() as conn:
            jobs = conn.execute(
                """SELECT j.next_due_at FROM jobs j JOIN agent_trigger_jobs m ON m.job_id=j.id
                   WHERE m.definition_id=? AND m.revision=? AND j.exhausted=0""", (trigger_id, revision),
            ).fetchall()
        if len(jobs) != 1:
            return None
        due = _utc(jobs[0]["next_due_at"])
        if not 0 < (due - datetime.now(timezone.utc)).total_seconds() < WINDOW:
            return None
        return _Plan(target, agent_id, trigger_id, revision, *versions, choice["event"], choice["language"], due.isoformat())

    def _active(self, grant):
        if grant is not self._grant or grant.state not in ("waiting", "preparing"):
            return False
        if grant.elapsed():
            grant.state = "expired"
            return False
        return True

    def _valid(self, grant):
        if not self._active(grant):
            return None
        plan = grant.plan
        try:
            available = self._available(plan.target.device)
            if (available and available[0] == plan.target and self._current(plan.target)
                    and self._versions(plan.target, plan.agent, plan.trigger_id, plan.revision)
                    == (plan.profile_version, plan.blueprint_version) and _target() == plan.target):
                return available if self._active(grant) else None
        except Exception:
            pass
        if self._active(grant):
            grant.state = "changed"
        return None

    def request(self, request, choice=None):
        with self.routines.changing:
            device = authenticate_device(request.app.state.db, request)["id"]
            available = self._available(device)
            grant = self._grant
            if grant and grant.plan.target.device == device:
                self._valid(grant)
            if not available or authenticate_device(request.app.state.db, request)["id"] != device:
                raise HTTPException(404, "notice_unavailable")
            target = available[0]
            if not grant or grant.plan.target != target:
                grant = None
            else:
                self._active(grant)  # Authentication may have taken us past the deadline.
            if choice is None:
                if not grant:
                    return {"state": "idle"}
                return grant.view()
            action = choice["action"]
            if action == "revoke":
                if not grant or grant.id != choice["id"] or grant.state not in ("waiting", "preparing"):
                    raise HTTPException(409, "notice_changed")
                self._offer, grant.state = None, "revoked"
                return {"id": grant.id, "state": grant.state}
            if ((self._grant and self._grant.state in ACTIVE)
                    or (self._worker is not None and self._worker.is_alive())):
                raise HTTPException(409, "notice_busy")
            try:
                plan = self._plan(target, choice)
            except Exception:
                plan = None
            if (plan is None or not self._current(target)
                    or authenticate_device(request.app.state.db, request)["id"] != device):
                raise HTTPException(409, "notice_changed")
            # The next occurrence can become due while checking the device or module.
            code = uuid.uuid4().hex
            due = _utc(plan.due_at)
            tick = _now()
            now = datetime.now(timezone.utc)
            if not 0 < (due - now).total_seconds() < WINDOW:
                raise HTTPException(409, "notice_changed")
            if action == "preview":
                self._offer = (code, tick + OFFER_SECONDS, plan, now + timedelta(seconds=OFFER_SECONDS))
                return {**plan.view(), "state": "preview", "offer": code,
                        "expires_in": OFFER_SECONDS, "window_seconds": WINDOW}
            if (not self._offer or self._offer[0] != choice["offer"]
                    or self._offer[1] <= tick or self._offer[2] != plan or self._offer[3] <= now):
                raise HTTPException(409, "notice_changed")
            self._offer = None
            self._grant = grant = _Grant(plan, code, tick + WINDOW, now + timedelta(seconds=WINDOW))
            return grant.view()

    def appointed(self, trigger, revision, scheduled, occurrence, task_id, agent, version):
        # Called under routines.changing after a successful appointment transaction.
        grant = self._grant
        if not grant or grant.state != "waiting" or grant.occurrence or grant.plan.trigger_id != trigger:
            return
        plan = grant.plan
        if (revision, agent, version) != (plan.revision, plan.agent, plan.blueprint_version) or scheduled != _utc(plan.due_at):
            grant.state = "changed"
            return
        grant.occurrence, grant.task_id = occurrence, task_id

    def close(self):
        with self.routines.changing:
            self._closed, self._offer = True, None
            if self._grant and self._grant.state in ("waiting", "preparing"):
                self._grant.state = "revoked"

    def _event(self, grant):
        if not grant.occurrence:
            return None
        with self.routines.runs.store.transaction() as conn:
            return self._read_event(conn, grant)

    def _read_event(self, conn, grant):
        plan = grant.plan
        task = conn.execute(
            """SELECT t.status FROM device_agent_appointments a JOIN tasks t ON t.id=a.task_id
               WHERE a.occurrence=? AND a.trigger_id=? AND a.task_id=? AND a.blueprint_id=?
               AND a.blueprint_version=? AND t.assignee_kind='agent' AND t.assignee=?""",
            (grant.occurrence, plan.trigger_id, grant.task_id, plan.agent, plan.blueprint_version, plan.agent_id),
        ).fetchone()
        rows = conn.execute(
            """SELECT start_request_id, blueprint_id, state, error_code, service_instance
               FROM device_agent_runs WHERE task_id=? ORDER BY rowid LIMIT ?""",
            (grant.task_id, len(RETRY_DELAYS) + 2),
        ).fetchall()
        if not task or len(rows) > len(RETRY_DELAYS) + 1:
            return "skip"
        for index, row in enumerate(rows):
            expected = f"{grant.occurrence}:{index}" if index else grant.occurrence
            if (row["blueprint_id"] != plan.agent or row["start_request_id"] != expected
                    or row["service_instance"] != self.routines.runs.instance
                    or row["error_code"] == "agent_run_stopped"):
                return "skip"
        if plan.event == "due":
            return "due"
        if not rows or rows[-1]["state"] == "running":
            return None
        last = rows[-1]
        if last["state"] == "completed":
            return "completed" if plan.event == "result" else "skip"
        if last["state"] not in ("interrupted", "blocked") or not last["error_code"]:
            return "skip"
        if last["error_code"] in TEMPORARY and len(rows) <= len(RETRY_DELAYS):
            return None
        return "error"

    def advance(self):
        # The existing poll loop calls this outside database transactions. A slow keyring
        # or transport must not stall scheduling, and does not create a second sender.
        with self.routines.changing:
            grant = self._grant
            if not grant or grant.state != "waiting":
                return
            try:
                if not self._valid(grant):
                    return
                event = self._event(grant)
                if not self._active(grant):
                    return
                if event == "skip":
                    grant.state = "skipped"
                elif event:
                    grant.state = "preparing"
                    self._worker = threading.Thread(target=self._deliver, args=(grant, event), daemon=True)
                    self._worker.start()
            except Exception:
                grant.state = "unconfirmed"

    def _reserve(self, grant, event):
        # The schedule is protected by routines.changing. Profile edits, logout
        # and task changes use the workspace database. Serialize the transition
        # with all three, after the last potentially slow module lookup.
        plan = grant.plan
        with self.routines.runs.store.transaction(write=True) as conn:
            versions = self._profile(conn, plan.target, plan.agent)
            current = self._read_event(conn, grant)
            if not self._active(grant):
                return False
            if (versions != (plan.profile_version, plan.blueprint_version) or current != event
                    or self._closed or _target() != plan.target):
                grant.state = "changed"
                return False
            grant.state = "sending"
        # Never hold a database transaction while calling the provider.
        return True

    def _deliver(self, grant, event):
        channel, confirmed = None, False
        try:
            with self.routines.changing:
                if not self._active(grant) or self._event(grant) != event:
                    return
                available = self._valid(grant)
                if not available:
                    return
            target, (config_type, channel_type), backend = available
            config = config_type(name="notice", connector_type="telegram", auth_type="token_ref",
                                 auth_config={"_secret_refs": {"bot_token": "notice"}},
                                 options={"owner_chat_id": target.chat})
            channel = channel_type(config, secret_adapter=_Token(target, backend))
            with self.routines.changing:
                if self._valid(grant) != available:
                    return
            if channel.connect() is not True:
                return
            send = channel.send_private_notice
            message, bot = MESSAGES[grant.plan.language][event], int(target.bot)
            with self.routines.changing:
                if (not self._active(grant) or self._event(grant) != event
                        or self._valid(grant) != available or not self._reserve(grant, event)):
                    return
            if grant.elapsed():
                with self.routines.changing:
                    grant.state = "expired"
                return
            confirmed = send(target.chat, message, expected_bot_id=bot) is True
        except Exception:
            pass  # The remote receipt and exception may contain private data.
        finally:
            if channel is not None:
                try:
                    channel.disconnect()
                except Exception:
                    pass
            with self.routines.changing:
                if grant is self._grant and grant.state in ("preparing", "sending"):
                    grant.state = "sent" if confirmed else "unconfirmed"


def build_notice_router():
    router = APIRouter()

    def access(request):
        if request_device_id(request) is None:
            raise HTTPException(403, "device_required")
        return request.app.state.routines.notices

    @router.get(PATH)
    def get_notice(request: Request) -> dict:
        if request.query_params:
            raise HTTPException(400, "invalid_notice")
        return access(request).request(request)

    @router.post(PATH)
    async def set_notice(request: Request) -> dict:
        service = access(request)
        return await run_in_threadpool(service.request, request, await _choice(request))

    return router


if __name__ == "__main__":
    selected = _target()
    if selected is None:
        raise SystemExit("Configure the device ID, owner chat ID and bot ID first.")
    print(selected.key)
