"""Loopback model chat for the shared GUI."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from mile201.adapters import AdapterRegistry
from mile201.db import Mile201DB
from mile201.device_auth import LOOPBACK_HOSTS, device_session_id, request_device_id

SLOT = "buddha_chat"  # Default slot in the shared GUI's chat page.
CHAT_ID_PATTERN = re.compile(r"slot:([A-Za-z0-9_-]{1,80}):[a-f0-9]{32}")
MAX_PROMPT_CHARS = 16_000
HISTORY_TURNS = 19  # Stay within ChatRuntime's message window before adding the prompt.


class GuiChatConfigError(ValueError):
    """The local GUI chat configuration is incomplete or unsafe."""


@dataclass(frozen=True)
class GuiChatConfig:
    base_url: str
    model: str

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


def configured_gui_chat(base_url: str | None = None, model: str | None = None) -> GuiChatConfig | None:
    url = base_url if base_url is not None else os.environ.get("MILE201_GUI_CHAT_BASE_URL")
    selected = model if model is not None else os.environ.get("MILE201_GUI_CHAT_MODEL")
    if url is None and selected is None:
        return None
    return GuiChatConfig((url or "").strip().rstrip("/"), (selected or "").strip())


class GuiChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    chat_id: str = Field(min_length=1, max_length=120, strict=True)
    agent_id: int | None = Field(default=None, gt=0, strict=True)


def _validate_chat_id(chat_id: str, agent_id: int | None) -> None:
    if agent_id is not None or chat_id.startswith("agent:"):
        raise HTTPException(422, "gui_chat_agent_profile_not_supported")
    if chat_id == "gui-web":
        return
    slot = CHAT_ID_PATTERN.fullmatch(chat_id)
    if slot is None:
        raise HTTPException(422, "gui_chat_invalid_id")
    if slot[1] != SLOT:
        raise HTTPException(422, "gui_chat_slot_not_configured")


class LoopbackModel:
    """OpenAI-compatible completion transport without proxy, credentials or tools."""

    def __init__(self, config: GuiChatConfig) -> None:
        self.config = config

    def get_default_model(self) -> str:
        return self.config.model

    async def probe(self) -> bool:
        try:
            data = await self._request("GET", "models", timeout=2.0)
            return any(row["id"] == self.config.model for row in data["data"])
        except (KeyError, TypeError, ValueError, RuntimeError):
            return False

    async def chat(
        self, messages: list[dict[str, Any]], tools: list | None = None, think: bool = True, model: str | None = None
    ) -> dict[str, Any]:
        if tools or (model is not None and model != self.config.model):
            raise ValueError("Unexpected tools or model")
        data = await self._request(
            "POST", "chat/completions", timeout=120.0,
            payload={"messages": messages, "model": self.config.model, "stream": False},
        )
        message = data["choices"][0]["message"]
        if message.get("tool_calls") or message.get("function_call"):
            return {"content": "", "tool_calls": [None]}
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Model did not return text")
        return {"content": content}

    async def _request(
        self, method: str, path: str, *, timeout: float, payload: dict[str, Any] | None = None,
    ) -> Any:
        import httpx

        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout) as client:
                options = {"json": payload} if payload is not None else {}
                response = await client.request(method, f"{self.config.base_url}/{path}", **options)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as exc:
            raise RuntimeError("Local model unavailable") from exc


def build_gui_chat_router(
    db: Mile201DB,
    adapters: AdapterRegistry,
    config: GuiChatConfig | None,
    *,
    auth_token: str | None,
    require_bearer: Callable[[Request], None],
    device_auth: bool,
) -> tuple[APIRouter, str | None]:
    token = (auth_token or "").strip()
    chat_module = adapters.get_loaded_module("201miles-chat") if config else None
    if not config:
        unavailable = "gui_chat_provider_not_configured"
    elif not device_auth and len(token) < 32:
        unavailable = "gui_chat_local_auth_not_configured"
    elif not all(callable(getattr(chat_module, name, None)) for name in ("ChatRuntime", "SQLiteChatStore")):
        unavailable = "gui_chat_library_unavailable"
    else:
        unavailable = None
    provider = LoopbackModel(config) if config and unavailable is None else None

    def binding_for(request: Request) -> str:
        identity = request_device_id(request) if device_auth else token
        values = [identity, config.base_url, config.model, SLOT] if config else []
        return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()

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

    router = APIRouter(prefix="/api/chat-control", dependencies=[Depends(require_local_gui_chat_access)])

    def read_history(chat_id: str, binding: str) -> list[sqlite3.Row]:
        try:
            turns = db.read_gui_chat_turns(chat_id, limit=HISTORY_TURNS)
        except sqlite3.Error as exc:
            raise HTTPException(503, "gui_chat_store_unavailable") from exc
        if turns and turns[-1]["binding"] != binding:
            raise HTTPException(409, "gui_chat_binding_changed")
        return turns

    @router.get("/history")
    def history(
        request: Request,
        chat_id: str | None = Query(default=None, min_length=1, max_length=120),
        limit: int = Query(default=30, ge=1, le=50),
        offset: int = Query(default=0, ge=0, le=2_147_483_647),
    ) -> dict[str, Any]:
        """Read completed GUI turns without contacting the provider or the control chat."""
        device = request_device_id(request)
        if not device_auth or not device:
            raise HTTPException(403, "gui_chat_device_required")
        if config is None:
            raise HTTPException(503, "gui_chat_provider_not_configured")
        params = request.query_params
        if set(params) - {"chat_id", "limit", "offset"} or len(params.multi_items()) != len(params):
            raise HTTPException(422, "gui_chat_invalid_history_parameters")
        binding = binding_for(request)
        try:
            if chat_id is None:
                rows = db.list_gui_chats(prefix=f"device:{device}:", binding=binding, limit=limit + 1, offset=offset)
                sessions = [
                    {"chat_id": row["public_id"], "title": " ".join(row["title"].split()),
                     "turn_count": row["turn_count"], "updated_at": None}
                    for row in rows[:limit]
                ]
                return {"ok": True, "sessions": sessions, "has_more": len(rows) > limit}
            _validate_chat_id(chat_id, None)
            rows = db.gui_chat_page(device_session_id(request, chat_id), binding=binding, limit=limit + 1, offset=offset)
        except sqlite3.Error as exc:
            raise HTTPException(503, "gui_chat_store_unavailable") from exc
        if rows is None:
            raise HTTPException(404, "gui_chat_not_found")
        # Schema v3 records sequence numbers, not timestamps.
        turns = [{**dict(row), "created_at": None} for row in reversed(rows[:limit])]
        return {"ok": True, "chat_id": chat_id, "turns": turns, "has_more": len(rows) > limit}

    @router.get("/readiness")
    async def readiness(
        request: Request,
        chat_id: str = Query(min_length=1, max_length=120),
        agent_id: int | None = Query(default=None, gt=0),
    ) -> dict[str, Any]:
        params = request.query_params
        if set(params) - {"chat_id", "agent_id"} or len(params.multi_items()) != len(params):
            raise HTTPException(422, "gui_chat_invalid_readiness_parameters")
        _validate_chat_id(chat_id, agent_id)
        if provider is not None:
            await run_in_threadpool(read_history, device_session_id(request, chat_id), binding_for(request))
        ready = provider is not None and await provider.probe()
        return {
            "ok": ready,
            "chat_id": chat_id,
            "readiness_state": "ready" if ready else "unavailable",
            "load_required": False,
            "reason_code": None if ready else unavailable or "gui_chat_model_unavailable",
        }

    @router.post("/chat")
    async def chat(request: Request, body: GuiChatRequest) -> dict[str, Any]:
        _validate_chat_id(body.chat_id, body.agent_id)
        if "agent_id" in body.model_fields_set and body.agent_id is None:
            raise HTTPException(422, "gui_chat_agent_profile_not_supported")
        if not body.prompt.strip():
            raise HTTPException(422, "gui_chat_empty_prompt")
        if provider is None:
            raise HTTPException(503, unavailable)

        stored_id = device_session_id(request, body.chat_id)
        binding = binding_for(request)
        turns = await run_in_threadpool(read_history, stored_id, binding)
        history = [
            {"role": role, "content": turn[column]}
            for turn in turns
            for role, column in (("user", "prompt"), ("assistant", "answer"))
        ]
        with closing(chat_module.SQLiteChatStore(":memory:")) as chat_store:
            chat_store.replace(body.chat_id, history)
            runtime = chat_module.ChatRuntime(provider, store=chat_store, max_tool_rounds=0)
            result = await runtime.process_result(body.prompt, body.chat_id)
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
        return {"ok": True, "chat_id": body.chat_id, "answer": result.answer}

    return router, unavailable
