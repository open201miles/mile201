"""FastAPI runtime host (:8000) and control router (:8081-compatible) for mile201."""

from __future__ import annotations

import hmac
import mimetypes
import os
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from mile201 import lease_api, task_leases
from mile201.account_access import AccountAccess
from mile201.adapters import AdapterRegistry
from mile201.agent_history import ROUTES as HISTORY_ROUTES
from mile201.agent_history import build_agent_history_router
from mile201.agent_memory import AgentMemory, build_agent_memory_router
from mile201.agent_profiles import MODEL_MISSING, build_agent_profile_router
from mile201.agent_runs import AgentRuns, build_agent_run_router
from mile201.blueprints import BlueprintStore, build_blueprint_router
from mile201.connection_check import PATH as CONNECTION_CHECK
from mile201.connection_check import build_connection_router
from mile201.db import (
    SCHEMA_VERSION,
    TASK_DESCRIPTION_LIMIT,
    VALID_FACKEL_PREFS,
    VALID_MESSAGE_ROLES,
    VALID_MODES,
    VALID_TASK_PRIORITIES,
    VALID_TASK_STATUSES,
    Mile201DB,
    TaskConflictError,
    ValidationError,
)
from mile201.device_auth import (
    ENROLL_PATH,
    DeviceAuthConfigError,
    authenticate_device,
    build_device_auth_router,
    device_session_id,
    public_session_fields,
    request_device_id,
    require_loopback,
)
from mile201.device_dashboard import build_device_dashboard_router
from mile201.governance import Locks, Rules, build_governance_router
from mile201.gui_chat import (
    BACKENDS,
    ChatProvider,
    GuiChatConfig,
    build_chat_provider_router,
    build_gui_chat_router,
    configured_gui_chat,
    list_models,
)
from mile201.gui_chat import SLOT as CHAT_SLOT
from mile201.gui_dist import MANIFEST, VerifiedGuiDist, configured_gui_dist, verify_gui_dist
from mile201.life import ROUTES as LIFE_ROUTES
from mile201.life import LifeStore, build_life_router
from mile201.life_sources import LifeViews
from mile201.maintenance import Maintenance, build_maintenance_router
from mile201.module_actions import build_module_actions_router
from mile201.notes import DeviceNotes, build_notes_router
from mile201.personal_summaries import build_summary_router, summary_grants, summary_reason
from mile201.personal_views import ROUTES as PERSONAL_ROUTES
from mile201.personal_views import build_personal_router
from mile201.roles import RoleLibrary, build_role_router, installed_module_sources
from mile201.routine_notice import RoutineNotices, build_notice_router
from mile201.routines import Routines
from mile201.scheduler import SchedulerConfiguration, build_scheduler_router
from mile201.skill_actions import SkillActions, build_skill_action_router

RUNTIME_VERSION = "0.1.0"
GUI_CAPABILITIES_SCHEMA = "mile201.gui.capabilities.v1"
GUI_BRAND_SCHEMA = "mile201.gui.brand.v1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ----------------------------------------------------------------------
# Request models
# ----------------------------------------------------------------------
class TaskCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    description: str = Field(default="", max_length=TASK_DESCRIPTION_LIMIT)
    status: str = Field(default="open")
    priority: str = Field(default="normal")
    assignee: str = Field(default="", max_length=200)
    assignee_kind: str | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TaskUpdateRequest(BaseModel):
    lease: lease_api.LeaseProof | None = None
    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=TASK_DESCRIPTION_LIMIT)
    status: str | None = Field(default=None)
    priority: str | None = Field(default=None)
    assignee: str | None = Field(default=None, max_length=200)
    assignee_kind: str | None = None
    tags: list[str] | None = Field(default=None)
    metadata: dict[str, Any] | None = Field(default=None)
    expected_version: int | None = Field(default=None, ge=1)


class SessionCreateRequest(BaseModel):
    id: str | None = Field(default=None, max_length=120)
    title: str = Field(default="", max_length=300)
    agent_id: str = Field(default="assistant", max_length=120)
    backend: str = Field(default="local", max_length=120)
    model: str = Field(default="", max_length=200)
    mode: str = Field(default="safe")
    metadata: dict[str, Any] = Field(default_factory=dict)


class MessageCreateRequest(BaseModel):
    role: str = Field(default="user")
    content: str = Field(..., min_length=1, max_length=100000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SlotUpdateRequest(BaseModel):
    slot_id: str = Field(..., min_length=1, max_length=120)
    updates: dict[str, Any] = Field(default_factory=dict)


class BackendSelectRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    model: str | None = Field(default=None, max_length=200)


class ModelSelectRequest(BaseModel):
    model: str = Field(..., min_length=1, max_length=200)


class ModeSelectRequest(BaseModel):
    mode: str


class ThinkToggleRequest(BaseModel):
    think: bool


class MaxToolRoundsRequest(BaseModel):
    rounds: int = Field(..., ge=0, le=1000)


class FackelRequest(BaseModel):
    preference: str


class ChatPromptRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=100000)
    chat_id: str = Field(default="tray-prompt", min_length=1, max_length=120)
    mode: str | None = Field(default=None)

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Prompt must not be blank")
        return value

    @field_validator("chat_id")
    @classmethod
    def validate_chat_id(cls, value: str) -> str:
        chat_id = value.strip()
        if not chat_id:
            raise ValueError("Chat ID must not be blank")
        return chat_id


class PermissionsUpdateRequest(BaseModel):
    permissions: dict[str, bool]


class TalkConfigUpdateRequest(BaseModel):
    persona: str | None = Field(default=None, max_length=120)
    operating_mode: str | None = Field(default=None, max_length=64)
    primary_model: str | None = Field(default=None, max_length=200)
    fast_relay_model: str | None = Field(default=None, max_length=200)
    summon_policy: str | None = Field(default=None, max_length=64)


class KvPutRequest(BaseModel):
    value: Any


# ----------------------------------------------------------------------
# Auth & GUI helpers
# ----------------------------------------------------------------------
def _make_auth_dependency(auth_token: str | None):
    expected = auth_token.strip() if auth_token else None

    def require_auth(request: Request) -> None:
        if not expected:
            return
        header = request.headers.get("Authorization", "")
        prefix = "Bearer "
        if not header.startswith(prefix):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="missing_bearer_token")
        candidate = header[len(prefix) :].strip()
        if not candidate or not hmac.compare_digest(candidate.encode(), expected.encode()):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid_bearer_token")

    return require_auth


def _gui_dist_info(dist: VerifiedGuiDist | None) -> dict[str, Any]:
    return {
        "configured": dist is not None,
        "available": dist is not None,
        "status": "installed" if dist is not None else "unavailable",
        "reason_code": "gui_dist_manifest_hashes_verified" if dist is not None else "gui_dist_not_configured",
        "files_verified": len(dist.files) if dist is not None else 0,
        "source_commit": dist.source_commit if dist is not None else None,
        "integrity_verified": dist is not None,
        "release_pin_verified": dist.release_pin_verified if dist is not None else None,
    }


def _serve_gui_asset(dist: VerifiedGuiDist, url_path: str) -> Response | None:
    if "%" in url_path and ("%2f" in url_path.lower() or "%5c" in url_path.lower()):
        return None
    try:
        decoded = unquote(url_path, encoding="utf-8", errors="strict")
    except UnicodeError:
        return None
    if "\\" in decoded or "\x00" in decoded or ".." in decoded.split("/"):
        return None
    rel = "index.html" if decoded in ("", "/") else decoded.lstrip("/")
    candidates = [rel]
    if rel != "index.html" and "." not in PurePosixPath(rel).name:
        candidates = [f"{rel.rstrip('/')}/index.html", f"{rel.rstrip('/')}.html", rel]
    for candidate in candidates:
        data = dist.manifest if candidate == MANIFEST else dist.files.get(candidate)
        if data is not None:
            return Response(content=data, media_type=_media_type(PurePosixPath(candidate)))
    return None


def _media_type(file_path: PurePosixPath) -> str:
    suffix = file_path.suffix.lower()
    if suffix == ".html":
        return "text/html; charset=utf-8"
    if suffix == ".js" or suffix == ".mjs":
        return "text/javascript; charset=utf-8"
    if suffix == ".css":
        return "text/css; charset=utf-8"
    guess = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    return f"{guess}; charset=utf-8" if guess.startswith("text/") else guess


def _build_status_payload(
    db: Mile201DB, adapters: AdapterRegistry, gui_info: dict[str, Any], *, device_id: str | None = None,
) -> dict[str, Any]:
    health = db.health_check()
    counts = db.counts(device_id=device_id)
    modules, _ = adapters.module_api_snapshot(db.list_modules())
    counts["modules"] = len(modules)
    available_count = sum(1 for item in modules if item["status"] == "available")
    return {
        "ok": health["ok"],
        "service": "mile201",
        "version": RUNTIME_VERSION,
        "schema_version": health["schema_version"],
        "journal_mode": health["journal_mode"],
        "observed_at": _utc_now(),
        "connected": True,
        "backend": db.get_kv("runtime.backend", "local"),
        "backend_cli": db.get_kv("runtime.backend_cli", ""),
        "model": db.get_kv("runtime.model", ""),
        "mode": db.get_kv("runtime.mode", "safe"),
        "think": bool(db.get_kv("runtime.think", True)),
        "max_tool_rounds": int(db.get_kv("runtime.max_tool_rounds", 12)),
        "fackel_preference": db.get_kv("runtime.fackel_preference", "compute"),
        "current_tool": db.get_kv("runtime.current_tool", ""),
        "last_tools": db.get_kv("runtime.last_tools", []),
        "sessions": counts["sessions"],
        "counts": counts,
        "gui": gui_info,
        "adapters": {
            "total": len(modules),
            "available": available_count,
            "unavailable": len(modules) - available_count,
        },
    }


# ----------------------------------------------------------------------
# Control API router (:8081-compatible, also mounted on :8000)
# ----------------------------------------------------------------------
def build_control_router(
    db: Mile201DB,
    adapters: AdapterRegistry,
    *,
    gui_info_fn: Any,
    require_auth: Any,
    chat: ChatProvider | None = None,
) -> APIRouter:
    """Create the :8081-compatible Control API router for tray and local control.

    With `chat`, the model routes show and change the host's real chat model.
    """
    from mile201 import telegram_assignment

    router = APIRouter(tags=["control"])

    def stored_slots() -> dict[str, Any]:
        slots = dict(db.get_kv("runtime.slots", {}))
        if chat and isinstance(slots.get(CHAT_SLOT), dict):  # A model saved here earlier has no effect.
            slots[CHAT_SLOT] = {key: value for key, value in slots[CHAT_SLOT].items() if key != "model"}
        return slots

    async def choose_model(model: str) -> None:
        active = chat.active.config
        if active is None or active.model != model:
            await chat.choose(active.backend if active else BACKENDS[0], model)

    @router.get("/health")
    def health() -> Response:
        try:
            available = db.health_check()["ok"]
        except (sqlite3.Error, OSError):
            available = False
        return JSONResponse(
            {"status": "ok" if available else "unavailable", "service": "mile201"},
            status_code=200 if available else 503,
        )

    @router.get("/api/status")
    def api_status(request: Request) -> dict[str, Any]:
        payload = _build_status_payload(db, adapters, gui_info_fn(), device_id=request_device_id(request))
        if chat:
            active = chat.active.config
            payload["model"] = active.model if active else ""
            if active:
                payload["backend"] = active.backend
        return payload

    @router.get("/api/backends")
    def api_backends() -> dict[str, Any]:
        backends = dict(db.get_kv("runtime.backends", {}))
        chat_available = adapters.probe_one("201miles-chat").available
        if "201miles-chat" in backends and isinstance(backends["201miles-chat"], dict):
            backends["201miles-chat"] = {**backends["201miles-chat"], "available": chat_available}
        return {"ok": True, "active": db.get_kv("runtime.backend", "local"), "backends": backends}

    @router.post("/api/backend", dependencies=[Depends(require_auth)])
    def api_set_backend(body: BackendSelectRequest) -> dict[str, Any]:
        db.set_kv("runtime.backend", body.name.strip())
        if body.model is not None:
            db.set_kv("runtime.model", body.model.strip())
        return {
            "ok": True,
            "backend": db.get_kv("runtime.backend"),
            "model": db.get_kv("runtime.model", ""),
        }

    @router.get("/api/models")
    async def api_models() -> dict[str, Any]:
        if chat:
            active = chat.active.config
            offered = await list_models(chat.url(active.backend if active else BACKENDS[0]))
            return {"ok": True, "active": active.model if active else "", "models": offered or []}
        return {
            "ok": True,
            "active": db.get_kv("runtime.model", ""),
            "models": db.get_kv("runtime.models", []),
        }

    @router.post("/api/model", dependencies=[Depends(require_auth)])
    async def api_set_model(body: ModelSelectRequest) -> dict[str, Any]:
        model = body.model.strip()
        if chat:
            await choose_model(model)
            return {"ok": True, "model": model}
        db.set_kv("runtime.model", model)
        models = list(db.get_kv("runtime.models", []))
        if model and model not in models:
            models.append(model)
            db.set_kv("runtime.models", models)
        return {"ok": True, "model": model}

    @router.post("/api/mode", dependencies=[Depends(require_auth)])
    def api_set_mode(body: ModeSelectRequest) -> dict[str, Any]:
        if body.mode not in VALID_MODES:
            raise HTTPException(status_code=422, detail=f"Invalid mode: {body.mode}")
        db.set_kv("runtime.mode", body.mode)
        return {"ok": True, "mode": body.mode}

    @router.post("/api/think", dependencies=[Depends(require_auth)])
    def api_set_think(body: ThinkToggleRequest) -> dict[str, Any]:
        db.set_kv("runtime.think", bool(body.think))
        return {"ok": True, "think": bool(body.think)}

    @router.post("/api/max_tool_rounds", dependencies=[Depends(require_auth)])
    def api_set_max_tool_rounds(body: MaxToolRoundsRequest) -> dict[str, Any]:
        db.set_kv("runtime.max_tool_rounds", int(body.rounds))
        return {"ok": True, "max_tool_rounds": int(body.rounds)}

    @router.post("/api/fackel", dependencies=[Depends(require_auth)])
    def api_set_fackel(body: FackelRequest) -> dict[str, Any]:
        if body.preference not in VALID_FACKEL_PREFS:
            raise HTTPException(status_code=422, detail=f"Invalid fackel preference: {body.preference}")
        db.set_kv("runtime.fackel_preference", body.preference)
        return {"ok": True, "preference": body.preference}

    @router.get("/api/slots")
    def api_get_slots(request: Request) -> dict[str, Any]:
        slots = stored_slots()
        slots.pop(telegram_assignment.MANAGED_SLOT, None)
        device = request_device_id(request)
        if device:
            # The store of the main app knows whether an agent can run; the separate control app does not.
            slots.update((getattr(request.app.state, "blueprints", None) or BlueprintStore(db)).slots(device))
        inbox = telegram_assignment.assignment(request) if device else None
        return {"ok": True, "slots": slots, **({"telegram": inbox} if inbox else {})}

    @router.post("/api/slots", dependencies=[Depends(require_auth)])
    async def api_update_slot(request: Request, body: SlotUpdateRequest) -> dict[str, Any]:
        if body.slot_id == telegram_assignment.MANAGED_SLOT:
            if set(await request.json()) != {"slot_id", "updates"}:
                raise HTTPException(422, "telegram_confirmation_required")
            current = await run_in_threadpool(telegram_assignment.assignment, request, body.updates)
            return {"ok": True, "slot_id": body.slot_id, "telegram": current}
        if body.slot_id.startswith("system-blueprint-"):
            raise HTTPException(status_code=422, detail="agent_profile_slot_read_only")  # Agents change on their role.
        updates = dict(body.updates)
        if chat and body.slot_id == CHAT_SLOT and "model" in updates:
            model = updates.pop("model")  # The host keeps its chat model in one place.
            if not isinstance(model, str) or not 0 < len(model.strip()) <= 200:
                raise HTTPException(status_code=422, detail="chat_provider_model_unknown")
            await choose_model(model.strip())
        # No await from here on: another change of the slots in between would be lost.
        slots = stored_slots()
        current = dict(slots.get(body.slot_id, {})) if isinstance(slots.get(body.slot_id), dict) else {}
        current.update(updates)
        slots[body.slot_id] = current
        db.set_kv("runtime.slots", slots)
        slots.pop(telegram_assignment.MANAGED_SLOT, None)
        return {"ok": True, "slot_id": body.slot_id, "slot": current, "slots": slots}

    @router.post("/api/chat", dependencies=[Depends(require_auth)])
    def api_chat(request: Request, body: ChatPromptRequest) -> dict[str, Any]:
        mode = body.mode or str(db.get_kv("runtime.mode", "safe"))
        if mode not in VALID_MODES:
            raise HTTPException(status_code=422, detail=f"Invalid mode: {mode}")
        backend = str(db.get_kv("runtime.backend", "local"))
        model = str(db.get_kv("runtime.model", ""))
        stored_id = device_session_id(request, body.chat_id)
        db.ensure_session(
            stored_id,
            title=body.chat_id,
            backend=backend,
            model=model,
            mode=mode,
        )
        user_msg = db.append_message(stored_id, role="user", content=body.prompt)
        turn = adapters.run_chat_turn(
            body.prompt,
            session_id=stored_id,
            backend=backend,
            model=model,
            mode=mode,
        )
        assistant_msg = db.append_message(
            stored_id,
            role="assistant",
            content=turn["answer"],
            metadata={"adapter": turn["adapter"], "degraded": turn["degraded"]},
        )
        return {
            "ok": turn["ok"],
            "chat_id": body.chat_id,
            "answer": turn["answer"],
            "adapter": turn["adapter"],
            "degraded": turn["degraded"],
            "mode": mode,
            "user_message": public_session_fields(user_msg, request),
            "assistant_message": public_session_fields(assistant_msg, request),
        }

    @router.get("/api/history")
    def api_history(request: Request, chat_id: str = Query(..., min_length=1)) -> dict[str, Any]:
        stored_id = device_session_id(request, chat_id)
        session = db.get_session(stored_id)
        if session is None:
            return {"ok": True, "chat_id": chat_id, "messages": []}
        messages = [public_session_fields(item, request) for item in db.list_messages(stored_id)]
        return {"ok": True, "chat_id": chat_id, "messages": messages}

    @router.get("/api/permissions")
    def api_get_permissions() -> dict[str, Any]:
        return {"ok": True, "permissions": db.get_kv("runtime.permissions", {})}

    @router.post("/api/permissions", dependencies=[Depends(require_auth)])
    def api_update_permissions(body: PermissionsUpdateRequest) -> dict[str, Any]:
        perms = dict(db.get_kv("runtime.permissions", {}))
        for k, v in body.permissions.items():
            perms[str(k)] = bool(v)
        db.set_kv("runtime.permissions", perms)
        return {"ok": True, "permissions": perms}

    @router.get("/api/talk/config")
    def api_get_talk_config() -> dict[str, Any]:
        return {"ok": True, "config": db.get_kv("runtime.talk_config", {})}

    @router.post("/api/talk/config", dependencies=[Depends(require_auth)])
    def api_update_talk_config(body: TalkConfigUpdateRequest) -> dict[str, Any]:
        cfg = dict(db.get_kv("runtime.talk_config", {}))
        for field_name in ("persona", "operating_mode", "primary_model", "fast_relay_model", "summon_policy"):
            val = getattr(body, field_name)
            if val is not None:
                cfg[field_name] = val
        db.set_kv("runtime.talk_config", cfg)
        return {"ok": True, "config": cfg}

    return router


# ----------------------------------------------------------------------
# Main FastAPI app (:8000) + Control standalone app (:8081)
# ----------------------------------------------------------------------
def _configure_common_middleware(
    app: FastAPI, *, device_db: Mile201DB | None, legacy_gate: Any,
) -> None:
    @app.middleware("http")
    async def add_security_headers(request: Request, call_next: Any) -> Response:
        path = request.scope["path"]
        private_api = path == "/api" or path.startswith("/api/")
        try:
            require_loopback(request)
            if private_api:
                if device_db is not None and (request.method, path) != ("POST", ENROLL_PATH):
                    request.state.device = await run_in_threadpool(authenticate_device, device_db, request)
                elif legacy_gate is not None:
                    legacy_gate(request)
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        else:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if private_api:
            response.headers["Cache-Control"] = "no-store"
        if private_api and device_db is not None:
            response.headers["X-GUI-Auth-Mode"] = "device"
        return response


def _legacy_token(auth_token: str | None, device_auth: bool) -> str | None:
    if device_auth:
        if auth_token is not None:
            raise DeviceAuthConfigError("A shared token requires legacy local authentication")
        return None
    token = auth_token if auth_token is not None else os.environ.get("MILE201_AUTH_TOKEN")
    if not (token or "").strip():
        raise DeviceAuthConfigError("Legacy local mode requires an explicit Bearer token")
    return token


def create_control_app(
    db: Mile201DB | None = None,
    *,
    db_path: Path | str | None = None,
    workspace: Path | None = None,
    auth_token: str | None = None,
    device_auth: bool = True,
    adapters: AdapterRegistry | None = None,
) -> FastAPI:
    """Create the standalone :8081 Control API FastAPI application."""
    token = _legacy_token(auth_token, device_auth)
    store = db or Mile201DB(db_path=db_path, workspace=workspace)
    store.init()
    registry = adapters or AdapterRegistry()
    registry.sync_to_db(store)
    require_auth = _make_auth_dependency(token)

    app = FastAPI(title="mile201 Control API", version=RUNTIME_VERSION)
    _configure_common_middleware(
        app, device_db=store if device_auth else None,
        legacy_gate=None if device_auth else require_auth,
    )
    app.state.db = store
    app.state.adapters = registry
    app.state.auth_token = token

    app.include_router(
        build_control_router(
            store,
            registry,
            gui_info_fn=lambda: {"configured": False, "available": False, "status": "unavailable"},
            require_auth=require_auth,
        )
    )
    return app


def create_app(
    db: Mile201DB | None = None,
    *,
    db_path: Path | str | None = None,
    workspace: Path | None = None,
    gui_dist_dir: Path | str | None = None,
    gui_manifest_sha256: str | None = None,
    gui_chat_config: GuiChatConfig | None = None,
    auth_token: str | None = None,
    device_auth: bool = True,
    role_module_pins: tuple[str, ...] = (),
    exported_roles: list[dict] | None = None,
    adapters: AdapterRegistry | None = None,
    include_control_routes: bool = True,
    title: str = "mile201 Runtime Host",
) -> FastAPI:
    """Create the main FastAPI runtime host application (:8000)."""
    dist_path = configured_gui_dist(gui_dist_dir)
    dist = verify_gui_dist(dist_path, expected_manifest_sha256=gui_manifest_sha256)
    if dist is not None:
        if not device_auth:
            raise DeviceAuthConfigError("The shared GUI requires local device authentication")
        device_auth = True
    token = _legacy_token(auth_token, device_auth)
    chat_config = gui_chat_config or configured_gui_chat()
    store = db or Mile201DB(db_path=db_path, workspace=workspace)
    store.init()
    registry = adapters or AdapterRegistry(gui_dist_dir=dist_path)
    installed = store.path.parent.parent if store.path.parent.name == "state" else None
    if registry.profile == "marker":
        source_root = installed if workspace is None or installed == Path(workspace).expanduser().resolve() else None
        sources = installed_module_sources(source_root, {spec.module_id: spec.repo_url for spec in registry.specs})
        registry.bind_installation(sources, dist_path, dist, workspace=source_root)
    registry.reuse_verified_gui(dist_path, dist)
    registry.sync_to_db(store)

    require_auth = _make_auth_dependency(token)

    runs = routines = None
    lifecycle = threading.Lock()
    active = 0
    started = False

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal active, started
        if runs is None:
            yield
            return
        # The same ASGI app can serve multiple overlapping lifespan contexts
        # on different threads. Never hold the lock across yield.
        with lifecycle:
            if active == 0:
                if started:
                    # Closed workers may still finish an old call. Never clear
                    # their shutdown events or reuse their service identity.
                    prepare_workers()
                    maintenance.routines = routines
                started = True
                try:
                    runs.open()
                    routines.open()
                except BaseException:
                    runs.close()
                    raise
            active += 1
        try:
            yield
        finally:
            with lifecycle:
                active -= 1
                if active == 0:
                    try:
                        routines.close()
                    finally:
                        runs.close()

    app = FastAPI(title=title, version=RUNTIME_VERSION, lifespan=lifespan)
    _configure_common_middleware(
        app, device_db=store if device_auth else None,
        legacy_gate=None if device_auth else require_auth,
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> Response:
        # FastAPI includes the failing input by default. A malformed receipt is
        # still private, even if the request contained a bad field or extra key.
        path = request.scope["path"]
        if path.startswith("/api/tasks/") and (
            "/lease" in path or (request.method in {"PATCH", "PUT"}
                                 and (not isinstance(exc.body, dict) or "lease" in exc.body))
        ):
            return JSONResponse({"detail": "task_lease_input_invalid"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    app.state.db = store
    app.state.adapters = registry
    app.state.gui_dist_dir = dist_path
    app.state.auth_token = token

    def gui_info() -> dict[str, Any]:
        return _gui_dist_info(dist)

    chat = ChatProvider(store, registry, chat_config, auth_token=token, device_auth=device_auth)
    if include_control_routes:
        app.include_router(
            build_control_router(store, registry, gui_info_fn=gui_info, require_auth=require_auth, chat=chat)
        )
    blueprints = None
    counts_device = None
    summaries = {}
    life_views = None
    personal_device = None
    if device_auth:
        app.include_router(build_device_auth_router(store))
        app.include_router(build_device_dashboard_router())
        app.include_router(lease_api.build_lease_router(store))

        if installed is not None and (workspace is None or installed == Path(workspace).expanduser().resolve()):
            counts_device = os.environ.get("MILE201_COUNTS_DEVICE_ID")
            personal_device = os.environ.get("MILE201_PERSONAL_DEVICE_ID")
            summaries = summary_grants()
            life_views = LifeViews(store.path.parent, registry)
            if life_views.grants:
                app.include_router(life_views.router())
        if summaries:
            app.include_router(build_summary_router(store.path.parent, summaries))
        if personal_device:
            app.include_router(build_personal_router(store.path.parent, personal_device))
        if counts_device:
            from mile201.personal_counts import personal_counts

            @app.get("/api/personal/counts", include_in_schema=False)
            def read_personal_counts(request: Request) -> dict[str, int]:
                if request_device_id(request) != counts_device:
                    raise HTTPException(404, "not_available")
                result = personal_counts(store.path.parent)
                if result is None:
                    raise HTTPException(503, "not_available")
                return result

        notes = DeviceNotes(store.path, registry)
        app.include_router(build_notes_router(notes))
        life = LifeStore(store.path, registry)
        app.include_router(build_life_router(life))
        rules = Rules(registry)
        locks = Locks(registry)
        app.include_router(build_governance_router(rules, locks))
        scheduler = SchedulerConfiguration(store.path, registry)
        app.include_router(build_scheduler_router(scheduler))
        accounts = AccountAccess(store.list_modules, registry)
        app.include_router(build_connection_router(store.list_modules, life, scheduler, accounts))
        app.include_router(accounts.router())
        roles = RoleLibrary(workspace or installed, role_module_pins, exported_roles)
        app.include_router(build_role_router(roles))
        app.state.blueprints = blueprints = BlueprintStore(store, roles)
        app.state.interface_chat = chat
        app.include_router(build_blueprint_router(blueprints))
        app.include_router(build_agent_profile_router(blueprints, chat))
        app.state.skill_actions = SkillActions(blueprints)
        app.include_router(build_skill_action_router(app.state.skill_actions))
        app.include_router(build_chat_provider_router(chat))
    app.include_router(build_gui_chat_router(
        store, chat, auth_token=token, require_bearer=require_auth, device_auth=device_auth, blueprints=blueprints,
    ))
    app.include_router(build_agent_history_router(store))
    if blueprints is not None:
        memory = AgentMemory(store.path, registry)

        def prepare_workers():
            nonlocal routines, runs
            runner = AgentRuns(store, blueprints, chat, memory)
            app.state.routines = routines = Routines(scheduler, runner)
            routines.notices = RoutineNotices(routines, store.list_modules, registry)
            blueprints.runner = runs = runner

        prepare_workers()
        maintenance = Maintenance(memory, scheduler, routines, database=store.path)
        app.include_router(build_agent_run_router(lambda: runs))
        app.include_router(build_notice_router())
        app.include_router(build_agent_memory_router(blueprints, memory))
        app.include_router(build_maintenance_router(maintenance))

    # ---- Tasks API ----------------------------------------------------
    @app.get("/api/tasks")
    def list_tasks(
        request: Request,
        task_status: str | None = Query(default=None, alias="status"),
        priority: str | None = Query(default=None),
        assigned_to: str | None = Query(default=None),
        ticket_lease_after: str | None = Query(default=None, max_length=31),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        try:
            if assigned_to is not None and request.query_params.getlist("assigned_to") != ["user"]:
                raise ValidationError("Unsupported personal task filter")
            items = store.list_tasks(status=task_status, priority=priority, limit=limit, offset=offset,
                                     personal=assigned_to == "user", lease_device=lease_api.local_device(request))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if runs:
            runs.mark_runs(request_device_id(request), items)
        extra = lease_api.ticket_list(store, request, ticket_lease_after)
        return {"ok": True, "tasks": items, "total": len(items), **extra}

    @app.post("/api/tasks", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_auth)])
    def create_task(body: TaskCreateRequest, request: Request) -> dict[str, Any]:
        if body.status not in VALID_TASK_STATUSES:
            raise HTTPException(status_code=422, detail=f"Unsupported task status: {body.status}")
        if body.priority not in VALID_TASK_PRIORITIES:
            raise HTTPException(status_code=422, detail=f"Unsupported task priority: {body.priority}")
        try:
            task = store.create_task(
                title=body.title,
                description=body.description,
                status=body.status,
                priority=body.priority,
                assignee=body.assignee,
                assignee_kind=body.assignee_kind,
                tags=body.tags,
                metadata=body.metadata,
                lease_device=lease_api.local_device(request),
            )
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if runs:
            runs.mark_runs(request_device_id(request), [task])
        return {"ok": True, "task": task}

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: int, request: Request) -> dict[str, Any]:
        task = store.get_task(task_id, lease_device=lease_api.local_device(request))
        if task is None:
            raise HTTPException(status_code=404, detail="task_not_found")
        if runs:
            runs.mark_runs(request_device_id(request), [task])
        return {"ok": True, "task": task}

    @app.patch("/api/tasks/{task_id}", dependencies=[Depends(require_auth)])
    @app.put("/api/tasks/{task_id}", dependencies=[Depends(require_auth)])
    def update_task(task_id: int, body: TaskUpdateRequest, request: Request) -> dict[str, Any]:
        try:
            updated = store.update_task(
                task_id,
                title=body.title,
                description=body.description,
                status=body.status,
                priority=body.priority,
                assignee=body.assignee,
                assignee_kind=body.assignee_kind,
                tags=body.tags,
                metadata=body.metadata,
                expected_version=body.expected_version,
                lease_device=lease_api.local_device(request),
                lease_proof=body.lease.pair() if body.lease else None,
            )
        except (TaskConflictError, task_leases.LeaseConflict) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="task_not_found")
        if runs:
            runs.mark_runs(request_device_id(request), [updated])
        return {"ok": True, "task": updated}

    # ---- Modules API --------------------------------------------------
    @app.get("/api/modules")
    def list_modules() -> dict[str, Any]:
        modules, composition = registry.module_api_snapshot(store.list_modules())
        available = sum(1 for item in modules if item["status"] == "available")
        return {
            "ok": True,
            "modules": modules,
            "composition": composition,
            "summary": {
                "total": len(modules),
                "available": available,
                "unavailable": len(modules) - available,
            },
        }

    @app.post("/api/modules/refresh", dependencies=[Depends(require_auth)])
    def refresh_modules() -> dict[str, Any]:
        rows = registry.sync_to_db(store)
        modules, composition = registry.module_api_snapshot(rows)
        available = sum(1 for item in modules if item["status"] == "available")
        return {
            "ok": True,
            "modules": modules,
            "composition": composition,
            "summary": {
                "total": len(modules),
                "available": available,
                "unavailable": len(modules) - available,
            },
        }

    module_actions, module_actions_configured = build_module_actions_router(
        workspace or installed, require_auth, refresh_modules,
    )
    app.include_router(module_actions)

    # ---- Chat Sessions API --------------------------------------------
    @app.get("/api/chat/sessions")
    def list_chat_sessions(
        request: Request,
        session_status: str | None = Query(default=None, alias="status"),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        try:
            sessions = store.list_sessions(status=session_status, limit=limit, offset=offset,
                                           device_id=request_device_id(request))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "sessions": [public_session_fields(row, request) for row in sessions], "total": len(sessions)}

    @app.post("/api/chat/sessions", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_auth)])
    def create_chat_session(request: Request, body: SessionCreateRequest) -> dict[str, Any]:
        if body.mode not in VALID_MODES:
            raise HTTPException(status_code=422, detail=f"Unsupported mode: {body.mode}")
        try:
            public_id = (body.id or f"sess-{uuid.uuid4().hex[:12]}").strip()
            session = store.create_session(
                session_id=device_session_id(request, public_id),
                title=body.title or public_id,
                agent_id=body.agent_id,
                backend=body.backend,
                model=body.model,
                mode=body.mode,
                metadata=body.metadata,
            )
        except ValidationError as exc:
            conflict = "exists" in str(exc)
            detail = "session_already_exists" if conflict else str(exc)
            raise HTTPException(status_code=409 if conflict else 422, detail=detail) from exc
        return {"ok": True, "session": public_session_fields(session, request)}

    @app.get("/api/chat/sessions/{session_id}")
    def get_chat_session(request: Request, session_id: str) -> dict[str, Any]:
        stored_id = device_session_id(request, session_id)
        session = store.get_session(stored_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session_not_found")
        return {
            "ok": True, "session": public_session_fields(session, request),
            "messages": [public_session_fields(item, request) for item in store.list_messages(stored_id)],
        }

    @app.post(
        "/api/chat/sessions/{session_id}/messages",
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_auth)],
    )
    def post_chat_session_message(request: Request, session_id: str, body: MessageCreateRequest) -> dict[str, Any]:
        if body.role not in VALID_MESSAGE_ROLES:
            raise HTTPException(status_code=422, detail=f"Unsupported role: {body.role}")
        try:
            msg = store.append_message(
                device_session_id(request, session_id),
                role=body.role,
                content=body.content,
                metadata=body.metadata,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="session_not_found") from exc
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "message": public_session_fields(msg, request)}

    # ---- KV State API -------------------------------------------------
    @app.get("/api/kv/{key}")
    def get_kv(key: str) -> dict[str, Any]:
        value = store.get_kv(key)
        if value is None:
            raise HTTPException(status_code=404, detail="kv_key_not_found")
        return {"ok": True, "key": key, "value": value}

    @app.put("/api/kv/{key}", dependencies=[Depends(require_auth)])
    def put_kv(key: str, body: KvPutRequest) -> dict[str, Any]:
        try:
            value = store.set_kv(key, body.value)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "key": key, "value": value}

    # ---- GUI Contract Endpoints ---------------------------------------
    @app.get("/api/gui/brand")
    def gui_brand() -> dict[str, Any]:
        return {
            "schema": GUI_BRAND_SCHEMA,
            "label": "mile201",
            "product": "mile201",
            "logo_text": "201",
            "logo_path": None,
            "theme": "ocean",
        }

    @app.get("/api/gui/backend-origin")
    def gui_backend_origin() -> dict[str, Any]:
        health = store.health_check()
        verified = bool(health["ok"])
        return {
            "mode": "local" if verified else "unknown",
            "declared_mode": "local",
            "connection_verified": verified,
            "schema_verified": verified,
            "instance_verified": verified,
            "adapter_binding_verified": True,
            "instance_label": "mile201",
            "reason_code": None if verified else "db_schema_incomplete",
            "observed_at": _utc_now(),
        }

    @app.get("/api/gui/capabilities")
    def gui_capabilities(request: Request) -> dict[str, Any]:
        g_info = gui_info()
        db_modules, _ = registry.module_api_snapshot(store.list_modules())
        modules_map: dict[str, Any] = {}
        missing_adapters: list[str] = []
        for mod in db_modules:
            is_avail = mod["status"] == "available"
            modules_map[mod["id"]] = {
                "adapter_registered": True,
                "available": is_avail,
                "runtime_verified": is_avail,
                "version": mod["version"] or None,
                "package_name": mod["package_name"] or None,
                "capabilities": mod["capabilities"],
                "reason_code": mod["detail"].get("reason") if not is_avail else "installed",
            }
            if not is_avail:
                missing_adapters.append(mod["id"])

        chat_config, chat_unavailable = chat.active.config, chat.active.unavailable
        auth_mode = "device-bearer" if device_auth else "bearer-token"
        endpoints = [
            {"method": "GET", "path": "/health", "kind": "read", "available": True, "auth": "none"},
            {"method": "GET", "path": "/api/status", "kind": "read", "available": True, "auth": "none"},
            {"method": "GET", "path": "/api/tasks", "kind": "read", "available": True, "auth": "none",
             "assigned_to_filters": ["user"]},
            {"method": "POST", "path": "/api/tasks", "kind": "write", "available": True, "auth": auth_mode,
             "assignee_kinds": ["text", "agent"]},
            {"method": "PATCH", "path": "/api/tasks/{id}", "kind": "write", "available": True, "auth": auth_mode,
             "assignee_kinds": ["text", "agent"]},
            {"method": "GET", "path": "/api/modules", "kind": "read", "available": True, "auth": "none"},
            {"method": "GET", "path": "/api/modules/skill-catalog", "kind": "read",
             "available": device_auth and module_actions_configured, "auth": "device-bearer"},
            {"method": "GET", "path": "/api/modules/catalog", "kind": "read",
             "available": device_auth and module_actions_configured, "auth": "device-bearer"},
            *(
                {"method": "POST", "path": f"/api/modules/{action}/{step}", "kind": "action",
                 "available": device_auth and module_actions_configured, "auth": "device-bearer"}
                for action in ("install", "remove") for step in ("preview", "apply")
            ),
            {"method": "GET", "path": "/api/chat/sessions", "kind": "read", "available": True, "auth": "none"},
            {"method": "POST", "path": "/api/chat/sessions", "kind": "write", "available": True, "auth": auth_mode},
            {"method": "POST", "path": "/api/chat", "kind": "action", "available": True, "auth": auth_mode},
            {"method": "GET", "path": "/api/chat-control/readiness", "kind": "read", "available": True,
             "auth": auth_mode},
            {"method": "GET", "path": "/api/chat-control/history", "kind": "read",
             "available": device_auth and chat_config is not None, "auth": auth_mode},
            {"method": "POST", "path": "/api/chat-control/chat", "kind": "action",
             "available": chat_unavailable is None, "auth": auth_mode,
             "reason_code": chat_unavailable},
            {"method": "GET", "path": "/api/slots", "kind": "read", "available": True, "auth": "none"},
            {"method": "POST", "path": "/api/slots", "kind": "write", "available": True, "auth": auth_mode},
            {"method": "GET", "path": "/api/permissions", "kind": "read", "available": True, "auth": "none"},
            {"method": "POST", "path": "/api/permissions", "kind": "write", "available": True, "auth": auth_mode},
            {"method": "GET", "path": "/api/gui/brand", "kind": "read", "available": True, "auth": "none"},
            {"method": "GET", "path": "/api/gui/backend-origin", "kind": "read", "available": True, "auth": "none"},
            {"method": "GET", "path": "/api/gui/capabilities", "kind": "read", "available": True, "auth": "none"},
        ]
        if life_views:
            endpoints.extend(life_views.capabilities(request_device_id(request)))
        for path, (granted_device, _) in summaries.items():
            if request_device_id(request) == granted_device:
                reason = summary_reason(path)
                endpoints.append({"method": "GET", "path": path, "kind": "read", "auth": auth_mode,
                                  "available": reason is None, "reason_code": reason})
        if personal_device and request_device_id(request) == personal_device:
            endpoints.extend({"method": "GET", "path": path, "kind": "read", "available": True, "auth": auth_mode}
                             for path in PERSONAL_ROUTES)
        if counts_device and request_device_id(request) == counts_device:
            endpoints.append({"method": "GET", "path": "/api/personal/counts", "kind": "read",
                              "available": True, "auth": auth_mode})
        for endpoint in endpoints:
            if endpoint["path"] != "/health":
                endpoint["auth"] = auth_mode
        pages = [
            {"id": "overview", "path": "/", "status": "configured", "missing": []},
            {"id": "tasks", "path": "/tasks", "status": "configured", "missing": []},
            {"id": "modules", "path": "/modules", "status": "configured", "missing": []},
            {"id": "chat", "path": "/chat", "status": "configured" if chat_unavailable is None else "unavailable",
             "missing": [] if chat_unavailable is None else [chat_unavailable]},
            {"id": "settings", "path": "/settings", "status": "configured", "missing": []},
        ]
        if device_auth:
            if lease_api.local_device(request):
                endpoints.extend(lease_api.capabilities())
            endpoints.extend(accounts.capabilities(request_device_id(request)))
            endpoints.extend(routines.notices.capabilities(request_device_id(request)))
            endpoints.append({"method": "GET", "path": CONNECTION_CHECK, "kind": "read",
                              "available": True, "auth": auth_mode})
            scheduler_reason = scheduler.status()["reason_code"]
            for page_id, page_path, reason, routes in (
                ("notes", "/notizen", notes.reason_code, (
                    ("GET", "/api/notes"), ("POST", "/api/notes"),
                    ("POST", "/api/notes/{id}/archive"), ("POST", "/api/notes/{id}/unarchive"),
                )),
                ("life", "/life", life.reason_code, LIFE_ROUTES),
                ("history", "/agenten/sessions", None, HISTORY_ROUTES),
                ("routines", "/routinen", scheduler_reason, (
                    ("GET", "/api/agent-triggers"), ("POST", "/api/agent-triggers"),
                    ("GET", "/api/agent-triggers/{id}"), ("PUT", "/api/agent-triggers/{id}"),
                    ("DELETE", "/api/agent-triggers/{id}"),
                )),
                ("roles", "/agenten/blueprints", roles.reason, (("GET", "/api/agenten/library"),)),
                ("rules", "/governance/regeln", rules.reason_code, tuple(
                    ("GET", f"/api/governance/{name}")
                    for name in ("policy-registry", "effective-policy", "decisions", "policies")
                )),
                ("locks", "/governance/sperren", locks.reason_code, (("GET", "/api/governance/locks"),)),
            ):
                pages.append({"id": page_id, "path": page_path,
                              "status": "configured" if reason is None else "unavailable",
                              "missing": [] if reason is None else [reason]})
                endpoints.extend(
                    {"method": method, "path": path, "kind": "read" if method == "GET" else "write",
                     "available": reason is None, "auth": auth_mode, "reason_code": reason}
                    for method, path in routes
                )
            endpoints.append({"method": "GET", "path": "/api/routines/export", "kind": "read",
                              "available": life.bundle_reason is None, "auth": auth_mode,
                              "reason_code": life.bundle_reason})
            memory_reason = maintenance.memory_reason
            backup_reason = maintenance.wartung_status()["error"]
            maintenance_missing = [
                item for item in (memory_reason, scheduler_reason, backup_reason) if item
            ]
            pages.append({
                "id": "maintenance",
                "path": "/maintenance",
                "status": "configured" if len(maintenance_missing) < 3 else "unavailable",
                "missing": maintenance_missing,
            })
            endpoints.extend((
                {"method": "GET", "path": "/api/memory/cognitive-state", "kind": "read",
                 "available": memory_reason is None, "auth": auth_mode, "reason_code": memory_reason},
                {"method": "GET", "path": "/api/daemon/status", "kind": "read",
                 "available": scheduler_reason is None, "auth": auth_mode, "reason_code": scheduler_reason},
                {"method": "GET", "path": "/api/wartung/status", "kind": "read",
                 "available": backup_reason is None, "auth": auth_mode, "reason_code": backup_reason},
            ))
            endpoints.extend(
                {"method": method, "path": path, "kind": kind, "available": True, "auth": auth_mode}
                for method, path, kind in (
                    ("GET", "/api/governance/status", "read"),
                    ("GET", "/api/scheduler/status", "read"),
                    ("GET", "/api/system/workers/models", "read"),
                    ("GET", "/api/system/core-agents", "read"),
                    ("POST", "/api/agents/{id}/memory-mode", "write"),
                    ("GET", "/api/agents/{id}/skill-actions", "read"),
                    ("POST", "/api/agents/{id}/skill-actions", "write"),
                    ("POST", "/api/agents/{id}/skill-actions/offer", "write"),
                    ("POST", "/api/agents/{id}/display-name", "write"),
                    ("GET", "/api/chat-provider", "read"),
                    ("POST", "/api/agent-studio/synthesize-prompt", "read"),
                    ("POST", "/api/agent-studio/route-preview", "read"),
                    ("GET", "/api/agent-studio/blueprints", "read"),
                    ("POST", "/api/agent-studio/blueprints", "write"),
                    ("GET", "/api/agent-studio/blueprints/{id}", "read"),
                    ("GET", "/api/agent-studio/runs", "read"),
                    ("GET", "/api/agent-studio/blueprints/{id}/runs/{run}", "read"),
                    ("DELETE", "/api/agent-studio/blueprints/{id}", "write"),
                    ("GET", "/api/agent-studio/blueprints/{id}/revisions", "read"),
                    ("GET", "/api/agent-studio/blueprints/{id}/revisions/diff", "read"),
                    ("GET", "/api/agent-studio/blueprints/{id}/revisions/{version}", "read"),
                    ("POST", "/api/agent-studio/blueprints/{id}/revisions/{version}/restore", "write"),
                )
            )
            endpoints.extend(
                {"method": method, "path": "/api/chat-provider", "kind": "write", "available": not chat.fixed,
                 "auth": auth_mode, "reason_code": "chat_provider_set_by_start_command" if chat.fixed else None}
                for method in ("PUT", "DELETE")
            )
            endpoints.append({"method": "POST", "path": "/api/agent-studio/blueprints/{id}/materialize", "kind": "write",
                              "available": chat_config is not None, "auth": auth_mode,
                              "reason_code": MODEL_MISSING if chat_config is None else None})
            endpoints.extend(
                {"method": method, "path": path, "kind": kind, "available": chat_unavailable is None, "auth": auth_mode,
                 "reason_code": chat_unavailable}
                for method, path, kind in (
                    ("POST", "/api/agent-studio/blueprints/{id}/start", "action"),
                    ("POST", "/api/agent-studio/blueprints/{id}/runs/{run}/stop", "action"),
                )
            )
            endpoints.extend(
                {"method": method, "path": path, "kind": kind, "available": memory.reason is None, "auth": auth_mode,
                 "reason_code": memory.reason}
                for method, path, kind in (
                    ("GET", "/api/agents/{id}/memory", "read"),
                    ("POST", "/api/agents/{id}/memory", "write"),
                    ("DELETE", "/api/agents/{id}/memory/{entry}", "write"),
                )
            )
        return {
            "schema": GUI_CAPABILITIES_SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "observed_at": _utc_now(),
            "system": {"id": "mile201", "adapter_version": RUNTIME_VERSION},
            "gui": {
                "status": g_info["status"],
                "reason_code": g_info["reason_code"],
                "source_commit": g_info.get("source_commit"),
                "files_verified": g_info["files_verified"],
                "integrity_verified": g_info["integrity_verified"],
                "release_pin_verified": g_info["release_pin_verified"],
            },
            "kit": {
                "installed": g_info["available"],
                "served": g_info["available"],
                "installed_files_verified": g_info["files_verified"],
                "reason_code": g_info["reason_code"],
                "release_pin_verified": g_info["release_pin_verified"],
            },
            "modules": modules_map,
            "pages": pages,
            "endpoints": endpoints,
            "missing_adapters": missing_adapters,
        }

    # ---- Optional static GUI dist/ or fallback landing page ------------
    @app.get("/", include_in_schema=False)
    def root_page(request: Request) -> Response:
        if dist is not None:
            return Response(content=dist.files["index.html"], media_type="text/html; charset=utf-8")
        if "application/json" in request.headers.get("accept", "").lower():
            return JSONResponse({"service": "mile201"})
        html = (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>mile201 Runtime Host</title></head><body>"
            "<h1>mile201 Runtime Host</h1>"
            "<p>Local-first runtime host active. No static GUI <code>dist/</code> mounted.</p>"
            "<ul>"
            "<li><a href='/health'>/health</a></li>"
            "<li><a href='/api/status'>/api/status</a></li>"
            "<li><a href='/api/tasks'>/api/tasks</a></li>"
            "<li><a href='/api/modules'>/api/modules</a></li>"
            "<li><a href='/api/chat/sessions'>/api/chat/sessions</a></li>"
            "<li><a href='/api/gui/capabilities'>/api/gui/capabilities</a></li>"
            "<li><a href='/docs'>/docs</a> (OpenAPI)</li>"
            + ("<li><a href='/token-dashboard'>Gerätezugang</a></li>" if device_auth else "")
            + "</ul></body></html>"
        )
        return HTMLResponse(content=html)

    @app.get("/daemon", include_in_schema=False)
    @app.get("/daemon/", include_in_schema=False)
    def daemon_page() -> Response:
        # The page needs mile200's daemon API. This host shows its schedules on /routinen.
        if dist is None:
            raise HTTPException(status_code=404, detail="not_found")
        return RedirectResponse("/routinen", status_code=307)

    @app.get("/{full_path:path}", include_in_schema=False)
    def static_gui_catchall(full_path: str) -> Response:
        if full_path.startswith("api/") or full_path == "api":
            raise HTTPException(status_code=404, detail="api_route_not_found")
        if dist is None:
            raise HTTPException(status_code=404, detail="not_found")
        asset = _serve_gui_asset(dist, f"/{full_path}")
        if asset is None:
            raise HTTPException(status_code=404, detail="asset_not_found")
        return asset

    return app
