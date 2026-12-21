"""Agents a paired device sets up from its saved roles.

A profile only records which role version and model an agent uses. Starting one
is `agent_runs`, which checks the role's rights before every start.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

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

AGENTS_SCHEMA = "bach.core-system-agents.v1"
MODEL_MISSING = "agent_profile_local_model_not_configured"
UNSUPPORTED_FIELDS = ("base_url", "model_url", "api_url", "api_key", "command", "tools")


def _configuration_version(device: str, agents: list[dict]) -> str:
    return _sha256(_json({"device": device, "agents": [[a["blueprint_id"], a["profile_version"]] for a in agents]}))


def build_agent_profile_router(store: BlueprintStore, chat: ChatProvider) -> APIRouter:
    router = APIRouter()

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
            conn.execute(
                """INSERT INTO device_agent_profiles
                   (blueprint_id, profile_version, blueprint_version, backend, model, configured_at, auto_work)
                   VALUES (?, 1, ?, ?, ?, ?, COALESCE(?, 0))
                   ON CONFLICT(blueprint_id) DO UPDATE SET profile_version=profile_version+1,
                   blueprint_version=excluded.blueprint_version, backend=excluded.backend, model=excluded.model,
                   configured_at=excluded.configured_at, auto_work=COALESCE(?, device_agent_profiles.auto_work)""",
                (blueprint_id, expected, config.backend, config.model, _utc_now(), auto_work, auto_work),
            )
            agents = store.agents(conn, device)
        agent = next(item for item in agents if item["blueprint_id"] == blueprint_id)
        return {"slot_id": agent["id"], "configuration_version": _configuration_version(device, agents),
                "profile_version": agent["profile_version"], "auto_work": agent["auto_work"], "worker_started": False}

    @router.get("/api/system/core-agents")
    def listing(device: DeviceID) -> dict:
        with store.transaction() as conn:
            agents = store.agents(conn, device)
        reason = chat.active.unavailable if store.runner else RUNTIME_UNAVAILABLE
        return {"schema": AGENTS_SCHEMA, "agents": agents, "configuration_version": _configuration_version(device, agents),
                "runtime_verified": reason is None, "runtime_reason_code": reason}

    @router.post("/api/agent-studio/blueprints/{blueprint_id}/materialize")
    async def materialize(blueprint_id: PathID, request: Request, device: DeviceID) -> dict:
        return await run_in_threadpool(save, device, blueprint_id, await _body(request))

    return router
