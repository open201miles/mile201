"""Short-lived, host-offered reads. No commands, arguments or approvals from a role or model."""
from __future__ import annotations

import re
import secrets
import threading
from collections import deque
from dataclasses import dataclass
from time import monotonic as _now
from typing import Callable

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from mile201.agent_memory import AgentID
from mile201.blueprints import BlueprintStore, DeviceID, _body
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
    reader: Callable[[str], str]
    deadline: float

    def summary(self) -> dict:
        return {key: getattr(self, key) for key in (
            "source_ref", "revision", "mode", "provider", "label", "profile_version", "blueprint_version",
        )}

    def owned_by(self, device: str, agent: int) -> bool:
        return (self.device, self.blueprint_id) == (device, agent)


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

    def _instruction(self, offer: _Offer) -> str:
        with self.store.transaction() as conn:
            profile = self.store.active_profile(conn, offer.blueprint_id, device=offer.device)
            if (profile["profile_version"], profile["blueprint_version"]) != (
                    offer.profile_version, offer.blueprint_version):
                raise HTTPException(409, "agent_profile_configuration_conflict")
            snapshot = self.store.revision(conn, offer.blueprint_id, offer.blueprint_version)["snapshot"]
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
                return role["prompt_text"]
        raise HTTPException(409, "agent_action_not_permitted")

    def approve(self, *, device: str, blueprint_id: int, profile_version: int, blueprint_version: int,
                source_ref: str, revision: str, mode: str, provider: str, label: str,
                reader: Callable[[str], str]) -> str:
        """Offer one fixed operation for five minutes. Its implementation and timeout belong to the host."""
        if (not all(isinstance(s, str) and s.strip() and s.isprintable() and len(s) <= 255
                    for s in (device, source_ref, revision, mode, provider, label))
                or not all(type(v) is int and v > 0 for v in (blueprint_id, profile_version, blueprint_version))
                or not callable(reader)):
            raise ValueError("invalid native read offer")
        offer = _Offer(device, blueprint_id, profile_version, blueprint_version, source_ref, revision,
                       mode, provider, label, reader, _now() + 300)
        self._instruction(offer)
        with self._lock:
            self._expire()
            if len(self._pending) >= 128:
                raise HTTPException(503, "agent_action_limit")
            key = secrets.token_hex(16)
            self._pending[key] = offer
            return key

    def revoke(self, key: str) -> None:
        with self._lock:
            self._pending.pop(key, None)

    def listing(self, device: str, agent: int) -> dict:
        with self.store.transaction() as conn:
            profile = self.store.active_profile(conn, agent, device=device)
        with self._lock:
            self._expire()
            pending = [{"approval_id": key, **v.summary()} for key, v in self._pending.items()
                       if v.owned_by(device, agent) and v.profile_version == profile["profile_version"]
                       and v.blueprint_version == profile["blueprint_version"]]
            recent = [item.copy() for d, a, item in self._recent if (device, agent) == (d, a)]
        return {"pending": pending, "recent": recent}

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
        try:
            assignment = begin_assignment(
                role_id="expert_role", mode="safe", agent_instance_id=f"system-blueprint-{agent}",
                backend_id=offer.provider, model_id="no-model", slot_id=offer.source_ref,
                task_id=f"read-{key}", initiated_by="paired-owner", event_recorder=events.append,
            )
        except Exception:
            raise HTTPException(503, "agent_assignment_unavailable") from None
        # Assignment may take time. Even a verified preflight does not authorize stale instructions.
        blocked = None
        try:
            instruction = self._instruction(offer)
            if offer.deadline <= _now():
                raise HTTPException(404, "agent_action_not_available")
        except HTTPException as exc:
            blocked = exc
        except Exception:
            blocked = HTTPException(503, "agent_role_source_unavailable")
        status, outcome = "interrupted", "not_run"
        if not blocked:
            status, outcome = "error", "error"
            try:
                value = offer.reader(instruction)
                if isinstance(value, str) and value in _OUTCOMES:
                    status, outcome = "completed", value
            except Exception:
                pass  # Never expose private adapter text or paths.
        try:
            finish_assignment(assignment=assignment, status=status, result=outcome, event_recorder=events.append)
        except Exception:
            status = "unconfirmed"
        item = {**offer.summary(), "assignment_id": assignment.assignment_id,
                "status": status, "outcome": outcome}
        if events:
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

    @router.post("/api/agents/{agent_id}/skill-actions")
    async def confirm(agent_id: AgentID, device: DeviceID, request: Request) -> dict:
        return await run_in_threadpool(
            actions.confirm, device, int(agent_id.removeprefix("system-blueprint-")), await _body(request),
        )

    return router
