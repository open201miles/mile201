"""Agents a paired device sets up from its saved roles.

The paired owner grants access separately from the role and any task. Starting an agent
is `agent_runs`, which checks the role's rights before every start.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from mile201.agent_memory import AgentID
from mile201.blueprints import (
    RUNTIME_UNAVAILABLE,
    BlueprintStore,
    DeviceID,
    PathID,
    _body,
    _expected,
    _json,
    _sha256,
)
from mile201.db import _utc_now
from mile201.gui_chat import ChatProvider
from mile201.task_identity import AGENT_ID

AGENTS_SCHEMA = "bach.core-system-agents.v1"
MODEL_MISSING = "agent_profile_local_model_not_configured"
UNSUPPORTED_FIELDS = ("base_url", "model_url", "api_url", "api_key", "command", "tools")


def _configuration_version(device: str, agents: list[dict]) -> str:
    return _sha256(_json({"device": device, "agents": [[a["blueprint_id"], a["profile_version"]] for a in agents]}))


def build_agent_profile_router(store: BlueprintStore, chat: ChatProvider) -> APIRouter:
    router = APIRouter()

    def permissions(conn, blueprint_id: int, payload: dict, *, binding: int | None = None) -> tuple[str, bool]:
        """Only explicit owner choices can grant access. A different role revision starts from zero."""
        row = conn.execute("SELECT * FROM device_agent_profiles WHERE blueprint_id=?", (blueprint_id,)).fetchone()
        if row is None and binding is None:
            raise HTTPException(404, "agent_not_set_up")
        same = row is not None and (binding is None or row["blueprint_version"] == binding)
        mode = payload.get("memory_mode", row["memory_mode"] if same else "none")
        allow = payload.get("allow_task_context", same and row["allow_task_context"] == 1)
        if type(allow) is not bool:
            raise HTTPException(422, "agent_task_context_invalid")
        if "memory_mode" in payload:
            store.runner.memory.validate_mode(mode)
        if not same or (mode, allow) != (row["memory_mode"], row["allow_task_context"]):
            if conn.execute("SELECT 1 FROM device_agent_runs WHERE blueprint_id=? AND state='running'",
                            (blueprint_id,)).fetchone():
                raise HTTPException(409, "agent_run_active")
        if row is not None and not same:
            store.runner.scheduler.require_paused(blueprint_id)
        return mode, allow

    def response(conn, device: str, blueprint_id: int) -> dict:
        agents = store.agents(conn, device)
        agent = next(item for item in agents if item["blueprint_id"] == blueprint_id)
        return {"slot_id": agent["id"], "configuration_version": _configuration_version(device, agents),
                "profile_version": agent["profile_version"], "memory_mode": agent["memory_mode"],
                "allow_task_context": agent["allow_task_context"]}

    def rename(device: str, blueprint_id: int, payload: dict) -> dict:
        if set(payload) != {"configuration_version", "display_name"}:
            raise HTTPException(422, "agent_display_name_invalid")
        value = payload["display_name"]
        if value is not None:
            if (not isinstance(value, str) or not value.isprintable() or not 1 <= len(value.strip()) <= 160
                    or AGENT_ID.fullmatch(value.strip().casefold())):
                raise HTTPException(422, "agent_display_name_invalid")
            value = value.strip()
        with store.transaction(write=True) as conn:
            profile = store.active_profile(conn, blueprint_id, device=device)
            agents = store.agents(conn, device)
            if payload["configuration_version"] != _configuration_version(device, agents):
                raise HTTPException(409, "agent_profile_configuration_conflict")
            if profile["display_name"] != value:
                conn.execute("""UPDATE device_agent_profiles SET display_name=?, profile_version=profile_version+1,
                                configured_at=? WHERE blueprint_id=?""", (value, _utc_now(), blueprint_id))
            title = store.revision(conn, blueprint_id, profile["blueprint_version"])["snapshot"]["title"]
            return {**response(conn, device, blueprint_id), "name": value or title, "display_name": value}

    @router.post("/api/agents/{agent_id}/display-name")
    async def change_name(agent_id: AgentID, request: Request, device: DeviceID) -> dict:
        return await run_in_threadpool(
            rename, device, int(agent_id.removeprefix("system-blueprint-")), await _body(request),
        )

    def change_grants(device: str, blueprint_id: int, payload: dict) -> dict:
        fields = set(payload) - {"configuration_version"}
        if not fields or not fields <= {"memory_mode", "allow_task_context"}:
            raise HTTPException(422, "agent_permissions_invalid")
        with store.transaction(write=True) as conn:
            store.active_profile(conn, blueprint_id, device=device)
            if payload.get("configuration_version") != _configuration_version(device, store.agents(conn, device)):
                raise HTTPException(409, "agent_profile_configuration_conflict")
            mode, allow = permissions(conn, blueprint_id, payload)
            conn.execute("""UPDATE device_agent_profiles SET memory_mode=?, allow_task_context=?,
                            profile_version=profile_version+1, configured_at=? WHERE blueprint_id=?""",
                         (mode, allow, _utc_now(), blueprint_id))
            return response(conn, device, blueprint_id)

    @router.post("/api/agents/{agent_id}/memory-mode")
    async def change(agent_id: AgentID, request: Request, device: DeviceID) -> dict:
        blueprint_id = int(agent_id.removeprefix("system-blueprint-"))
        return await run_in_threadpool(change_grants, device, blueprint_id, await _body(request))

    def save(device: str, blueprint_id: int, payload: dict) -> dict:
        expected = _expected(payload, creation_allowed=False)
        execution = payload.get("execution")
        if not isinstance(execution, dict):
            raise HTTPException(422, "agent_profile_execution_required")
        auto_work = execution.get("auto_work")
        if "auto_work" in execution and type(auto_work) is not bool:
            raise HTTPException(422, "agent_profile_invalid_auto_work")
        with store.transaction(write=True) as conn:
            blueprint = store.find(conn, device, blueprint_id=blueprint_id)
            current = _configuration_version(device, store.agents(conn, device))
            if blueprint["version"] != expected or payload.get("configuration_version") != current:
                raise HTTPException(409, "agent_profile_configuration_conflict")
            config = chat.active.config
            if config is None:
                raise HTTPException(503, MODEL_MISSING)
            if any(field in execution for field in UNSUPPORTED_FIELDS):
                raise HTTPException(422, "agent_profile_execution_fields_not_supported")
            if (execution.get("backend"), execution.get("model")) != (config.backend, config.model):
                raise HTTPException(422, MODEL_MISSING)
            if execution.get("mode") != "safe" or execution.get("model_fallbacks", []) != []:
                raise HTTPException(422, "agent_profile_safe_local_only")
            mode, allow = permissions(conn, blueprint_id, payload, binding=expected)
            conn.execute(
                """INSERT INTO device_agent_profiles
                   (blueprint_id, profile_version, blueprint_version, backend, model, configured_at,
                    auto_work, memory_mode, allow_task_context)
                   VALUES (?, 1, ?, ?, ?, ?, COALESCE(?, 0), ?, ?)
                   ON CONFLICT(blueprint_id) DO UPDATE SET profile_version=profile_version+1,
                   blueprint_version=excluded.blueprint_version, backend=excluded.backend, model=excluded.model,
                   configured_at=excluded.configured_at,
                   auto_work=CASE WHEN device_agent_profiles.blueprint_version=excluded.blueprint_version
                                       AND ? IS NULL THEN device_agent_profiles.auto_work
                                  ELSE excluded.auto_work END,
                   memory_mode=excluded.memory_mode, allow_task_context=excluded.allow_task_context""",
                (blueprint_id, expected, config.backend, config.model, _utc_now(), auto_work, mode, allow, auto_work),
            )
            profile = store.active_profile(conn, blueprint_id, device=device)
            return {**response(conn, device, blueprint_id), "auto_work": bool(profile["auto_work"]), "worker_started": False}

    @router.get("/api/system/core-agents")
    def listing(device: DeviceID) -> dict:
        with store.transaction() as conn:
            agents = store.agents(conn, device)
            slot = store.runner.slot_status(conn) if store.runner else "unavailable"
        reason = chat.active.unavailable if store.runner else RUNTIME_UNAVAILABLE
        return {"schema": AGENTS_SCHEMA, "agents": agents, "configuration_version": _configuration_version(device, agents),
                "runtime_verified": reason is None, "runtime_reason_code": reason,
                "memory_modes": store.runner.memory.modes, "memory_unavailable_reason": store.runner.memory.context_reason,
                "task_context_supported": True, "run_slot": slot}

    @router.post("/api/agent-studio/blueprints/{blueprint_id}/materialize")
    async def materialize(blueprint_id: PathID, request: Request, device: DeviceID) -> dict:
        return await run_in_threadpool(save, device, blueprint_id, await _body(request))

    return router
