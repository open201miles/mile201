"""Loopback model chat for the shared GUI."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import ssl
from contextlib import closing
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from mile201 import chat_handoffs, role_dispatch
from mile201.adapters import AdapterRegistry
from mile201.blueprints import ROLE_SLOT, BlueprintStore
from mile201.db import Mile201DB
from mile201.device_auth import LOOPBACK_HOSTS, authenticate_device, device_session_id, request_device_id
from mile201.model_turns import ModelTurns
from mile201.role_composition import DYNAMIC_SLOT, compose, dynamic_chat

SLOT = "buddha_chat"  # Default slot in the shared GUI's chat page.
CHAT_ID_PATTERN = re.compile(r"slot:([A-Za-z0-9_-]{1,80}):[a-f0-9]{32}")
MAX_PROMPT_CHARS = 16_000
HISTORY_TURNS = 19  # Stay within ChatRuntime's message window before adding the prompt.
# Local providers the shared GUI can name, each with its own default address.
DEFAULT_URLS = {"ollama": "http://127.0.0.1:11434/v1", "lmstudio": "http://127.0.0.1:1234/v1"}
BACKENDS = tuple(DEFAULT_URLS)
PROVIDER_SCHEMA = "mile201.chat-provider.v1"
SAVED_PROVIDER = "gui_chat_provider"
# Loopback is plain HTTP. An empty context saves httpx from loading all certificates on every request (about 1 s).
NO_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
CONNECT_SECONDS = 0.5  # Windows tries a closed port for 2 s before it gives up.


class GuiChatConfigError(ValueError):
    """The local GUI chat configuration is incomplete or unsafe."""


@dataclass(frozen=True)
class GuiChatConfig:
    base_url: str
    model: str
    backend: str = "ollama"

    def __post_init__(self) -> None:
        try:
            url = urlsplit(self.base_url)
            valid = (
                url.scheme == "http" and url.hostname in LOOPBACK_HOSTS and url.port is not None
                and url.port > 0 and url.username is None and url.password is None
                and url.path == "/v1" and not url.query and not url.fragment
                and not any(char.isspace() for char in self.base_url)
            )
        except ValueError:
            valid = False
        if not valid:
            raise GuiChatConfigError("GUI chat URL must be an explicit HTTP loopback address, port and /v1 path")
        if not self.model.strip() or len(self.model) > 200:
            raise GuiChatConfigError("GUI chat requires an explicit model name (1–200 characters)")
        if self.backend not in BACKENDS:
            raise GuiChatConfigError("GUI chat backend must be ollama or lmstudio")


def configured_gui_chat(
    base_url: str | None = None, model: str | None = None, backend: str | None = None,
) -> GuiChatConfig | None:
    url = base_url if base_url is not None else os.environ.get("MILE201_GUI_CHAT_BASE_URL")
    selected = model if model is not None else os.environ.get("MILE201_GUI_CHAT_MODEL")
    if url is None and selected is None:
        return None
    label = backend or os.environ.get("MILE201_GUI_CHAT_BACKEND") or "ollama"
    return GuiChatConfig((url or "").strip().rstrip("/"), (selected or "").strip(), label)


async def _loopback_json(
    base_url: str, method: str, path: str, *, timeout: float | None, payload: dict[str, Any] | None = None,
) -> Any:
    import httpx

    try:
        limits = httpx.Timeout(timeout, connect=CONNECT_SECONDS)
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=limits, verify=NO_TLS) as client:
            options = {"json": payload} if payload is not None else {}
            response = await client.request(method, f"{base_url}/{path}", **options)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as exc:
        raise RuntimeError("Local model unavailable") from exc


async def list_models(base_url: str) -> list[str] | None:
    """The model names a local provider offers, or None when it does not answer."""
    try:
        data = await _loopback_json(base_url, "GET", "models", timeout=2.0)
        return [row["id"] for row in data["data"] if isinstance(row["id"], str) and 0 < len(row["id"].strip()) <= 200]
    except (KeyError, TypeError, ValueError, RuntimeError):
        return None


class GuiChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    chat_id: str = Field(min_length=1, max_length=120, strict=True)
    agent_id: int | None = Field(default=None, gt=0, strict=True)


def _chat_slot(chat_id: str, agent_id: int | None = None) -> str:
    if agent_id is not None or chat_id.startswith("agent:"):
        raise HTTPException(422, "gui_chat_agent_profile_not_supported")
    if chat_id == "gui-web":
        return SLOT
    slot = CHAT_ID_PATTERN.fullmatch(chat_id)
    if slot is None:
        raise HTTPException(422, "gui_chat_invalid_id")
    return slot[1]


CHAT_TIMEOUT_SECONDS = 120.0


class LoopbackModel:
    """OpenAI-compatible completion transport without proxy, credentials or tools."""

    def __init__(self, config: GuiChatConfig, timeout: float | None = CHAT_TIMEOUT_SECONDS) -> None:
        self.config, self.timeout = config, timeout

    def get_default_model(self) -> str:
        return self.config.model

    async def probe(self) -> bool:
        return self.config.model in (await list_models(self.config.base_url) or ())

    async def chat(
        self, messages: list[dict[str, Any]], tools: list | None = None, think: bool = True, model: str | None = None
    ) -> dict[str, Any]:
        if tools or (model is not None and model != self.config.model):
            raise ValueError("Unexpected tools or model")
        data = await _loopback_json(
            self.config.base_url, "POST", "chat/completions", timeout=self.timeout,
            payload={"messages": messages, "model": self.config.model, "stream": False},
        )
        message = data["choices"][0]["message"]
        if message.get("tool_calls") or message.get("function_call"):
            return {"content": "", "tool_calls": [None]}
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Model did not return text")
        return {"content": content}


@dataclass(frozen=True)
class ActiveChat:
    """Provider snapshot. Replacement invalidates a waiter, never an in-flight call."""

    config: GuiChatConfig | None
    unavailable: str | None
    module: Any = None

    @property
    def provider(self) -> LoopbackModel | None:
        return LoopbackModel(self.config) if self.config and self.unavailable is None else None


class _ForegroundModel(LoopbackModel):
    """Claim the provider for one call, including calls made to shorten a long history."""

    def __init__(self, selection: ActiveChat, turns: ModelTurns, confirm: Callable[[], Awaitable[None]]) -> None:
        assert selection.config is not None
        super().__init__(selection.config)
        self.selection, self.turns, self.confirm = selection, turns, confirm
        self.denied: HTTPException | None = None

    async def chat(self, *args, **kwargs) -> dict[str, Any]:
        # The runtime may treat a failed summary as optional. A denied call
        # must also prevent a subsequent completion and retain its HTTP reason.
        if self.denied is not None:
            raise self.denied
        async with self.turns.foreground(self.selection):
            try:
                await self.confirm()
            except HTTPException as exc:
                self.denied = exc
                raise
            return await super().chat(*args, **kwargs)


class ChatProvider:
    """The host's one local chat model: fixed by the start command, or chosen in the GUI and saved."""

    def __init__(
        self, db: Mile201DB, adapters: AdapterRegistry, command_line: GuiChatConfig | None, *,
        auth_token: str | None, device_auth: bool,
    ) -> None:
        self.db, self.adapters, self.fixed = db, adapters, command_line is not None
        self._local_auth = device_auth or len((auth_token or "").strip()) >= 32
        self.turns = ModelTurns()
        self.use(command_line or self._saved())

    def _saved(self) -> GuiChatConfig | None:
        try:
            saved = self.db.get_kv(SAVED_PROVIDER)
            return GuiChatConfig(DEFAULT_URLS[saved["backend"]], saved["model"], saved["backend"])
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    def use(self, config: GuiChatConfig | None) -> None:
        module = self.adapters.get_loaded_module("201miles-chat") if config else None
        if config is None:
            unavailable = "gui_chat_provider_not_configured"
        elif not self._local_auth:
            unavailable = "gui_chat_local_auth_not_configured"
        elif not all(callable(getattr(module, name, None)) for name in ("ChatRuntime", "SQLiteChatStore")):
            unavailable = "gui_chat_library_unavailable"
        else:
            unavailable = None
        self.active = ActiveChat(config, unavailable, module)

    def url(self, backend: str) -> str:
        config = self.active.config
        return config.base_url if config and config.backend == backend else DEFAULT_URLS[backend]

    def save(self, config: GuiChatConfig | None) -> None:
        self.db.set_kv(SAVED_PROVIDER, {"backend": config.backend, "model": config.model} if config else None)
        self.use(config)

    def confirm_selection(self, snapshot: ActiveChat) -> None:
        # A reset followed by choosing the same model is a new selection too.
        current = self.active
        if current is not snapshot:
            if current.unavailable:
                raise HTTPException(503, current.unavailable)
            raise HTTPException(409, "gui_chat_binding_changed")

    def require_editable(self) -> None:
        if self.fixed:
            raise HTTPException(409, "chat_provider_set_by_start_command")

    async def change(self, config: GuiChatConfig | None) -> None:
        self.require_editable()
        try:
            await run_in_threadpool(self.save, config)
        except sqlite3.Error as exc:
            raise HTTPException(503, "chat_provider_store_unavailable") from exc

    async def choose(self, backend: str, model: str) -> None:
        """Use a model the local provider really offers."""
        self.require_editable()
        url = DEFAULT_URLS[backend]
        models = await list_models(url)
        if models is None:
            raise HTTPException(503, "chat_provider_not_reachable")
        if model not in models:
            raise HTTPException(422, "chat_provider_model_unknown")
        await self.change(GuiChatConfig(url, model, backend))


class ChatProviderChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: Literal["ollama", "lmstudio"]
    model: str = Field(min_length=1, max_length=200)


def build_chat_provider_router(chat: ChatProvider) -> APIRouter:
    """Let a paired device see the local providers and choose the host's chat model."""

    def require_device(request: Request) -> None:
        if request_device_id(request) is None:
            raise HTTPException(401, "device_credential_required")

    router = APIRouter(prefix="/api/chat-provider", dependencies=[Depends(require_device)])

    @router.get("")
    async def read() -> dict[str, Any]:
        active = chat.active
        offers = dict(zip(BACKENDS, await asyncio.gather(*(list_models(chat.url(name)) for name in BACKENDS))))
        config, reason = active.config, active.unavailable
        if reason is None and config.model not in (offers[config.backend] or ()):
            reason = "gui_chat_model_unavailable"
        return {
            "schema": PROVIDER_SCHEMA,
            "editable": not chat.fixed,
            "selected": {"backend": config.backend, "model": config.model} if config else None,
            "available": reason is None,
            "reason_code": reason,
            "backends": [{"id": name, "reachable": models is not None, "models": models or []}
                         for name, models in offers.items()],
        }

    @router.put("")
    async def choose(body: ChatProviderChoice) -> dict[str, Any]:
        await chat.choose(body.backend, body.model)
        return await read()

    @router.delete("")
    async def reset() -> dict[str, Any]:
        await chat.change(None)
        return await read()

    return router


def model_reason(execution: dict[str, Any], persona: str, config: GuiChatConfig | None, chat_module: Any) -> str | None:
    """Why a role or agent cannot use the host's local model, or None when it can.

    The host has one model. A role saved with an earlier one goes on with the model chosen now.
    """
    if config is None:
        return None
    if execution.get("backend") not in (None, "", *BACKENDS):
        return "blueprint_local_model_not_configured"
    if execution.get("model_fallbacks"):
        return "blueprint_local_fallbacks_not_supported"
    if len(persona) + 2_000 > chat_module.ChatRuntime.MAX_CONTEXT_CHARS:
        return "blueprint_role_prompt_exceeds_chat_context"
    return None


async def ask_model(
    chat_module: Any, provider: LoopbackModel, persona: str, prompt: str, chat_id: str,
    history: list[dict[str, str]] | None = None,
) -> Any:
    """One tool-free model turn with the saved role prompt. Nothing is stored."""
    with closing(chat_module.SQLiteChatStore(":memory:")) as chat_store:
        chat_store.replace(chat_id, history or [])
        runtime = chat_module.ChatRuntime(provider, system_prompt=persona, store=chat_store, max_tool_rounds=0)
        return await runtime.process_result(prompt, chat_id)


def build_gui_chat_router(
    db: Mile201DB,
    chat_provider: ChatProvider,
    *,
    auth_token: str | None,
    require_bearer: Callable[[Request], None],
    device_auth: bool,
    blueprints: BlueprintStore | None = None,
) -> APIRouter:
    token = (auth_token or "").strip()

    # Keep one conversation ordered through history save without occupying the
    # model. Completed conversations leave no permanent lock or session index.
    conversations: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def binding_for(config: GuiChatConfig) -> str:
        """Whose chat a stored turn is. A paired device and a role version are part of the stored chat ID already."""
        # ponytail: an old chat goes on with the model chosen now, because every provider is on this computer.
        # A provider elsewhere must ask before it gets the earlier turns.
        values = ["device"] if device_auth else [token, config.base_url, config.model, SLOT]
        return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()

    def resolve_role(request: Request, slot: str, *, include_deleted: bool = False) -> dict[str, Any] | None:
        """Load the saved role version a chat slot names. The default slot has no role."""
        if slot == SLOT:
            return None
        if DYNAMIC_SLOT.fullmatch(slot) and blueprints is not None:
            # Completed turns are addressed by the owning device and original slot, even after removal.
            return None if include_deleted else dynamic_chat(blueprints.library, slot)
        role = ROLE_SLOT.fullmatch(slot)
        if role is None or blueprints is None:
            raise HTTPException(422, "gui_chat_slot_not_configured")
        blueprint_id, version = map(int, role.groups())
        device = request_device_id(request)
        if include_deleted:
            return blueprints.owned_revision(device, blueprint_id, version, include_deleted=True)
        with blueprints.transaction() as conn:
            blueprints.find(conn, device, blueprint_id=blueprint_id)
            return {"snapshot": blueprints.execution_snapshot(conn, device, blueprint_id, version)}

    def role_model_reason(role: dict[str, Any] | None, active: ActiveChat) -> str | None:
        if role is None:
            return None
        snapshot = role["snapshot"]
        if reason := blueprints.source_reason(snapshot, verify=True):
            return reason
        execution = snapshot["contractus"].get("execution", {})
        return model_reason(execution, snapshot["persona_prompt"], active.config, active.module)

    def confirm_access(request: Request, slot: str, role: dict[str, Any] | None) -> None:
        # History may have blocked on a concurrent writer. An initial read is not a lasting grant.
        if role:
            if reason := blueprints.source_reason(role["snapshot"], verify=True):
                raise HTTPException(409, reason)
            # A saved chat can disappear during the last source lookup. Read its owned
            # revision afterwards and finish with the live credential for both slot kinds.
            if resolve_role(request, slot) != role:
                raise HTTPException(409, "agent_role_source_changed")
        if device_auth and authenticate_device(db, request)["id"] != request_device_id(request):
            raise HTTPException(401, "device_credential_invalid")

    def require_local_gui_chat_access(request: Request) -> None:
        if request.client is None or request.client.host not in LOOPBACK_HOSTS:
            raise HTTPException(403, "gui_chat_loopback_only")
        if device_auth:
            if request_device_id(request) is None:
                raise HTTPException(401, "device_credential_required")
            return
        if len(token) < 32:
            raise HTTPException(503, "gui_chat_local_auth_not_configured")
        require_bearer(request)

    router = APIRouter(dependencies=[Depends(require_local_gui_chat_access)])

    def read_history(chat_id: str, binding: str) -> list[sqlite3.Row]:
        try:
            turns = db.read_gui_chat_turns(chat_id, limit=HISTORY_TURNS)
        except sqlite3.Error as exc:
            raise HTTPException(503, "gui_chat_store_unavailable") from exc
        if not device_auth and turns and turns[-1]["binding"] != binding:
            raise HTTPException(409, "gui_chat_binding_changed")
        return turns

    @router.get("/api/system/workers/models")
    async def role_models(backend: str = Query(min_length=1, max_length=32)) -> dict[str, Any]:
        """Offer the one configured local model to the GUI's role editor."""
        active = chat_provider.active
        reason = active.unavailable
        if reason is None:
            if backend != active.config.backend:
                reason = "gui_chat_backend_not_configured"
            elif not await active.provider.probe():
                reason = "gui_chat_model_unavailable"
        return {"models": [active.config.model] if reason is None else [], "available": reason is None,
                "reason_code": reason}

    @router.get("/api/chat-control/history")
    def history(
        request: Request,
        chat_id: str | None = Query(default=None, min_length=1, max_length=120),
        slot_id: str = Query(default=SLOT, min_length=1, max_length=80),
        limit: int = Query(default=30, ge=1, le=50),
        offset: int = Query(default=0, ge=0, le=2_147_483_647),
    ) -> dict[str, Any]:
        """Read completed GUI turns without contacting the provider or the control chat."""
        device = request_device_id(request)
        if not device_auth or not device:
            raise HTTPException(403, "gui_chat_device_required")
        if chat_provider.active.config is None:
            raise HTTPException(503, "gui_chat_provider_not_configured")
        params = request.query_params
        if (
            set(params) - {"chat_id", "slot_id", "limit", "offset"} or {"chat_id", "slot_id"} <= set(params)
            or len(params.multi_items()) != len(params)
        ):
            raise HTTPException(422, "gui_chat_invalid_history_parameters")
        # A deleted role keeps its transcripts readable, like its revisions.
        resolve_role(request, _chat_slot(chat_id) if chat_id else slot_id, include_deleted=True)
        try:
            if chat_id is None:
                rows = db.list_gui_chats(prefix=f"device:{device}:", slot=slot_id, general="gui-web" if slot_id == SLOT else "",
                                         limit=limit + 1, offset=offset)
                sessions = [
                    {"chat_id": row["public_id"], "title": " ".join(row["title"].split()),
                     "turn_count": row["turn_count"], "updated_at": None}
                    for row in rows[:limit]
                ]
                return {"ok": True, "sessions": sessions, "has_more": len(rows) > limit}
            rows = db.gui_chat_page(device_session_id(request, chat_id), limit=limit + 1, offset=offset)
        except sqlite3.Error as exc:
            raise HTTPException(503, "gui_chat_store_unavailable") from exc
        if rows is None:
            raise HTTPException(404, "gui_chat_not_found")
        # Schema v3 records sequence numbers, not timestamps.
        turns = [
            {"sequence": row["sequence"], "prompt": row["prompt"], "answer": row["answer"], "created_at": None,
             **({"handoff": chat_handoffs.receipt(row)} if row["generation"] is not None else {})}
            for row in reversed(rows[:limit])
        ]
        return {"ok": True, "chat_id": chat_id, "turns": turns, "has_more": len(rows) > limit}

    if device_auth and blueprints is not None:
        @router.post(chat_handoffs.PATH)
        def handoff(request: Request, body: chat_handoffs.Handoff) -> dict[str, Any]:
            if not body.confirm_shared_task or not body.title.strip():
                raise HTTPException(422, "gui_chat_handoff_confirmation_required")
            slot = _chat_slot(body.chat_id)
            role = resolve_role(request, slot)
            active = chat_provider.active
            if active.unavailable or blueprints.runner is None:
                raise HTTPException(503, active.unavailable or "gui_chat_handoff_unavailable")
            confirm_access(request, slot, role)
            record = blueprints.runner.start_chat_task(
                request_device_id(request), device_session_id(request, body.chat_id), binding_for(active.config), body, active,
            )
            return {"ok": True, "chat_id": body.chat_id, "sequence": body.sequence, "handoff": record}

    @router.get("/api/chat-control/readiness")
    async def readiness(
        request: Request,
        chat_id: str = Query(min_length=1, max_length=120),
        agent_id: int | None = Query(default=None, gt=0),
    ) -> dict[str, Any]:
        params = request.query_params
        if set(params) - {"chat_id", "agent_id"} or len(params.multi_items()) != len(params):
            raise HTTPException(422, "gui_chat_invalid_readiness_parameters")
        role = await run_in_threadpool(resolve_role, request, _chat_slot(chat_id, agent_id))
        active = chat_provider.active
        reason = active.unavailable or await run_in_threadpool(role_model_reason, role, active)
        if reason is None:
            await run_in_threadpool(read_history, device_session_id(request, chat_id), binding_for(active.config))
            if not await active.provider.probe():
                reason = "gui_chat_model_unavailable"
        context = {}
        if role:
            snapshot = role["snapshot"]
            sources = [item["id"] for item in snapshot.get("role_bindings", [])]
            if direct := snapshot.get("direct_source"):
                sources.append(direct)
            context = {"role_context": {"title": snapshot["title"], "sources": sources}}
        return {
            **context,
            "ok": reason is None,
            "chat_id": chat_id,
            "readiness_state": "ready" if reason is None else "unavailable",
            "load_required": False,
            "reason_code": reason,
        }

    @router.post("/api/chat-control/chat")
    async def chat(request: Request, body: GuiChatRequest, response: Response) -> dict[str, Any]:
        slot = _chat_slot(body.chat_id, body.agent_id)
        if "agent_id" in body.model_fields_set and body.agent_id is None:
            raise HTTPException(422, "gui_chat_agent_profile_not_supported")
        if not body.prompt.strip():
            raise HTTPException(422, "gui_chat_empty_prompt")
        role = await run_in_threadpool(resolve_role, request, slot)
        active = chat_provider.active
        if active.unavailable:
            raise HTTPException(503, active.unavailable)
        if reason := await run_in_threadpool(role_model_reason, role, active):
            raise HTTPException(409, reason)

        stored_id = device_session_id(request, body.chat_id)
        async with conversations.setdefault(stored_id, asyncio.Lock()):
            chat_provider.confirm_selection(active)
            return await admitted_chat(request, body, slot, role, active, stored_id, response)

    async def admitted_chat(request: Request, body: GuiChatRequest, slot: str,
                            role: dict[str, Any] | None, active: ActiveChat, stored_id: str,
                            response: Response) -> dict[str, Any]:
        binding = binding_for(active.config)
        turns = await run_in_threadpool(read_history, stored_id, binding)
        history = [
            {"role": speaker, "content": turn[column]}
            for turn in turns
            for speaker, column in (("user", "prompt"), ("assistant", "answer"))
        ]
        persona, route = "", None
        if role:
            persona, route = await run_in_threadpool(compose, blueprints.library, role["snapshot"], body.prompt)
            if reason := model_reason({}, persona, active.config, active.module):
                raise HTTPException(409, reason)
        assignment = None
        if role:
            assignment = await run_in_threadpool(
                role_dispatch.appoint, role["snapshot"], route, active.config, body.prompt,
                agent=slot, task="chat", session=body.chat_id,
            )
        async def confirm_call() -> None:
            if await request.is_disconnected():
                raise HTTPException(409, "gui_chat_disconnected")
            await run_in_threadpool(confirm_access, request, slot, role)
            chat_provider.confirm_selection(active)

        ending = "interrupted"
        try:
            provider = _ForegroundModel(active, chat_provider.turns, confirm_call)
            result = await ask_model(active.module, provider, persona, body.prompt, body.chat_id, history)
            if provider.denied is not None:
                raise provider.denied
            ending = "completed" if result.ok else "error"
        except asyncio.CancelledError:
            ending = "interrupted"
            raise
        finally:
            if assignment:
                assignment.close(ending)
        if not result.ok:
            if result.status == "tool_limit":
                raise HTTPException(502, "gui_chat_model_requested_tools")
            raise HTTPException(502, "gui_chat_model_failed")

        sequence = turns[-1]["sequence"] + 1 if turns else 1
        try:
            saved = await run_in_threadpool(db.save_gui_chat_turn, stored_id, sequence, binding, body.prompt, result.answer)
        except sqlite3.Error as exc:
            raise HTTPException(503, "gui_chat_store_unavailable") from exc
        if not saved:
            raise HTTPException(409, "gui_chat_concurrent_turn")
        if device_auth and blueprints is not None:
            response.headers["X-Mile201-Chat-Sequence"] = str(sequence)
        return {"ok": True, "chat_id": body.chat_id, "answer": result.answer, **({"route": route} if route else {}),
                **({"role_assignment": assignment.evidence} if assignment else {})}

    return router
