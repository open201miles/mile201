"""Short-lived, host-offered reads. No commands, arguments or approvals from a role or model."""
from __future__ import annotations

import re
import secrets
import threading
from collections import deque
from dataclasses import dataclass
from time import monotonic as _now
from typing import Callable
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from mile201.agent_memory import AgentID
from mile201.blueprints import BlueprintStore, DeviceID, _body
from mile201.pingpong_reader import PingPongReader, Revoked
from mile201.role_composition import source_reason

_OUTCOMES = frozenset({"available", "unavailable", "idle", "ready", "pending", "ok"})


@dataclass(frozen=True)
class _Offer:
    device: str
    blueprint_id: int
    profile_version: int
    blueprint_version: int
    source_ref: str
    revision: str
    mode: str
    provider: str
    label: str
    reader: Callable[[str], str] | PingPongReader
    deadline: float

    def summary(self) -> dict:
        return {key: getattr(self, key) for key in (
            "source_ref", "revision", "mode", "provider", "label", "profile_version", "blueprint_version",
        )}

    def owned_by(self, device: str, agent: int) -> bool:
        return (self.device, self.blueprint_id) == (device, agent)


def _read_event(events: list[dict], expected: dict, status: str, outcome: str | None = None) -> bool:
    """Confirm exactly one start and one matching end, without publishing adapter details."""
    if len(events) != (1 if outcome is None else 2) or not isinstance(events[-1], dict):
        return False
    event = events[-1]
    expected_type = "assignment.started" if outcome is None else "assignment.ended"
    if (event.get("event") != expected_type or event.get("status") != status
            or event.get("result") != outcome or any(event.get(k) != v for k, v in expected.items())):
        return False
    if outcome is None:
        return not event.get("ended_at")
    return (event.get("started_at") == events[0].get("started_at")
            and event.get("session_id") == events[0].get("session_id"))


class SkillActions:
    """Private to one host process. Only trusted application code can supply a bounded reader."""

    def __init__(self, store: BlueprintStore):
        self.store = store
        self._lock = threading.Lock()
        self._pending: dict[str, _Offer] = {}
        # Keep scalar receipts only. Never retain readers, prompts or raw tool output here.
        self._recent: deque[tuple[str, int, dict]] = deque(maxlen=256)

    def _expire(self):
        now = _now()
        self._pending = {k: v for k, v in self._pending.items() if v.deadline > now}

    def _bound_snapshot(self, offer: _Offer) -> dict:
        with self.store.transaction() as conn:
            profile = self.store.active_profile(conn, offer.blueprint_id, device=offer.device)
            if (profile["profile_version"], profile["blueprint_version"]) != (
                    offer.profile_version, offer.blueprint_version):
                raise HTTPException(409, "agent_profile_configuration_conflict")
            return self.store.revision(conn, offer.blueprint_id, offer.blueprint_version)["snapshot"]

    def _instruction(self, offer: _Offer) -> str:
        snapshot = self._bound_snapshot(offer)
        if snapshot.get("persona_role") != "expert_role" or self.store.library is None:
            raise HTTPException(409, "agent_action_not_permitted")
        library = self.store.library.current(verify=True)
        if reason := source_reason(library, snapshot):
            raise HTTPException(409, reason)
        if not any(item["id"] == offer.source_ref and item["source_revision"] == offer.revision
                   for item in snapshot.get("role_bindings", [])):
            raise HTTPException(409, "agent_action_not_permitted")
        for role in library.roles:
            if (role["id"] == offer.source_ref and role.get("skill_id")
                    and role["source_revision"] == offer.revision
                    and offer.mode in role["modes"] and offer.provider in role["providers"]):
                if isinstance(offer.reader, PingPongReader):
                    try:
                        offer.reader.verify_role(role)
                    except Revoked:
                        raise HTTPException(409, "agent_action_not_permitted") from None
                return role["prompt_text"]
        raise HTTPException(409, "agent_action_not_permitted")

    def approve(self, *, device: str, blueprint_id: int, profile_version: int, blueprint_version: int,
                source_ref: str, revision: str, mode: str, provider: str, label: str,
                reader: Callable[[str], str] | PingPongReader) -> str:
        """Offer one fixed operation for five minutes. Its implementation and timeout belong to the host."""
        if (not all(isinstance(s, str) and s.strip() and s.isprintable() and len(s) <= 255
                    for s in (device, source_ref, revision, mode, provider, label))
                or not all(type(v) is int and v > 0 for v in (blueprint_id, profile_version, blueprint_version))
                or not (callable(reader) or isinstance(reader, PingPongReader))):
            raise ValueError("invalid native read offer")
        offer = _Offer(device, blueprint_id, profile_version, blueprint_version, source_ref, revision,
                       mode, provider, label, reader, _now() + 300)
        self._instruction(offer)
        with self._lock:
            self._expire()
            if isinstance(reader, PingPongReader):
                for key, pending in list(self._pending.items()):
                    if pending.owned_by(device, blueprint_id) and isinstance(pending.reader, PingPongReader):
                        if pending.reader == reader:
                            return key
                        del self._pending[key]
            if len(self._pending) >= 128:
                raise HTTPException(503, "agent_action_limit")
            key = secrets.token_hex(16)
            self._pending[key] = offer
            return key

    @staticmethod
    def _reader(device: str, agent: int) -> PingPongReader | None:
        reader = PingPongReader.load(device, agent)
        if reader is None:
            return None
        try:
            from agents_heart import begin_assignment, finish_assignment
        except ImportError:
            return None
        return reader if callable(begin_assignment) and callable(finish_assignment) else None

    def offer(self, device: str, agent: int, payload: dict) -> dict:
        if (set(payload) != {"source_ref", "revision", "profile_version", "blueprint_version"}
                or any(type(payload[k]) is not int or payload[k] <= 0 for k in ("profile_version", "blueprint_version"))
                or any(not isinstance(payload[k], str) for k in ("source_ref", "revision"))):
            raise HTTPException(422, "invalid_agent_action")
        reader = self._reader(device, agent)
        if not reader:
            raise HTTPException(404, "agent_action_not_available")
        summary = reader.summary()
        if any(summary[k] != v for k, v in payload.items()):
            raise HTTPException(409, "agent_action_not_permitted")
        key = self.approve(device=device, blueprint_id=agent, **summary, reader=reader)
        return {"approval_id": key, **summary}

    def revoke(self, key: str) -> None:
        with self._lock:
            self._pending.pop(key, None)

    def listing(self, device: str, agent: int) -> dict:
        with self.store.transaction() as conn:
            profile = self.store.active_profile(conn, agent, device=device)
        reader = self._reader(device, agent)
        if reader is not None:
            try:
                self._instruction(_Offer(device, agent, **reader.summary(), reader=reader, deadline=_now() + 300))
            except HTTPException:
                reader = None
        with self._lock:
            self._expire()
            pending = [{"approval_id": key, **v.summary()} for key, v in self._pending.items()
                       if v.owned_by(device, agent) and v.profile_version == profile["profile_version"]
                       and v.blueprint_version == profile["blueprint_version"]
                       and (not isinstance(v.reader, PingPongReader) or v.reader == reader)]
            recent = [item.copy() for d, a, item in self._recent if (device, agent) == (d, a)]
        result = {"pending": pending, "recent": recent}
        if reader:
            result["available_read"] = reader.summary()
        return result

    def confirm(self, device: str, agent: int, payload: dict) -> dict:
        key = payload.get("approval_id")
        if (set(payload) != {"approval_id", "confirm"} or payload["confirm"] is not True
                or not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key)):
            raise HTTPException(422, "invalid_agent_action")
        with self._lock:
            self._expire()
            offer = self._pending.get(key)
            if not offer or not offer.owned_by(device, agent):
                raise HTTPException(404, "agent_action_not_available")
            # Consume before all other work, including failures. A retry must never run a second read.
            del self._pending[key]
        try:
            from agents_heart import begin_assignment, finish_assignment
        except ImportError:
            raise HTTPException(503, "agent_assignment_unavailable") from None
        self._instruction(offer)
        events: list[dict] = []
        if offer.deadline <= _now():
            raise HTTPException(404, "agent_action_not_available")
        fields = dict(role_id="expert_role", agent_instance_id=f"system-blueprint-{agent}",
                      backend_id=offer.provider, model_id="no-model", slot_id=offer.source_ref,
                      task_id=f"read-{key}", initiated_by="paired-owner")

        def record(event):
            events.append(dict(event) if isinstance(event, dict) else {})

        try:
            assignment = begin_assignment(**fields, mode="safe", event_recorder=record)
        except Exception:
            raise HTTPException(503, "agent_assignment_unavailable") from None
        # Assignment may take time. Even a verified preflight does not authorize stale instructions.
        blocked = None
        started = False
        key_id = None
        try:
            raw_id = getattr(assignment, "assignment_id", None)
            if isinstance(raw_id, str) and str(UUID(raw_id)) == raw_id:
                key_id = raw_id
            fields["assignment_id"] = key_id
            started = key_id is not None and _read_event(events, fields, "started")
            if not started:
                raise HTTPException(503, "agent_assignment_unavailable")
            reader = offer.reader
            prepared = reader.prepare() if isinstance(reader, PingPongReader) else reader
            instruction = self._instruction(offer)
            if isinstance(reader, PingPongReader):
                reader.verify_config()
            # Reading an installed source may take longer than a profile change or device logout.
            # Re-open the short transaction after all filesystem and provider work has finished.
            self._bound_snapshot(offer)
            if offer.deadline <= _now():
                raise HTTPException(404, "agent_action_not_available")
        except Revoked:
            blocked = HTTPException(409, "agent_action_not_permitted")
        except HTTPException as exc:
            blocked = exc
        except Exception:
            blocked = HTTPException(503, "agent_role_source_unavailable" if started else "agent_assignment_unavailable")
        status, outcome = "interrupted", "not_run"
        if not blocked:
            status, outcome = "error", "error"
            try:
                value = prepared(instruction)
                if isinstance(value, str) and value in _OUTCOMES:
                    status, outcome = "completed", value
            except Revoked:
                blocked = HTTPException(409, "agent_action_not_permitted")
                status, outcome = "interrupted", "not_run"
            except Exception:
                pass  # Never expose private adapter text or paths.
        try:
            finish_assignment(assignment=assignment, status=status, result=outcome, event_recorder=record)
            if not started or not _read_event(events, fields, status, outcome):
                status = "unconfirmed"
        except Exception:
            status = "unconfirmed"
        item = {**offer.summary(), "assignment_id": key_id, "status": status, "outcome": outcome}
        if started and status != "unconfirmed":
            item["started_at"] = events[0].get("started_at")
            item["ended_at"] = events[-1].get("ended_at")
        with self._lock:
            self._recent.appendleft((device, agent, item))
        if blocked:
            raise blocked
        if status != "completed":
            raise HTTPException(503, "agent_action_" + status)
        return item


def build_skill_action_router(actions: SkillActions) -> APIRouter:
    router = APIRouter()

    @router.get("/api/agents/{agent_id}/skill-actions")
    def listing(agent_id: AgentID, device: DeviceID) -> dict:
        return actions.listing(device, int(agent_id.removeprefix("system-blueprint-")))

    @router.post("/api/agents/{agent_id}/skill-actions/offer")
    async def offer(agent_id: AgentID, device: DeviceID, request: Request) -> dict:
        return await run_in_threadpool(
            actions.offer, device, int(agent_id.removeprefix("system-blueprint-")), await _body(request),
        )

    @router.post("/api/agents/{agent_id}/skill-actions")
    async def confirm(agent_id: AgentID, device: DeviceID, request: Request) -> dict:
        return await run_in_threadpool(
            actions.confirm, device, int(agent_id.removeprefix("system-blueprint-")), await _body(request),
        )

    return router
