"""Device-granted, read-only prompt context. Only an authenticated owner edits notes via USMC."""

from __future__ import annotations

import hashlib
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Path as ApiPath
from starlette.concurrency import run_in_threadpool

from mile201.adapters import AdapterRegistry
from mile201.blueprints import BlueprintStore, DeviceID, _body

MEMORY_SCHEMA = "mile201.agent-memory.v1"
MODULE_IDS = ("usmc", "USMC")  # Default catalog, marker profile.
MAX_ENTRY_CHARS = 1_000
MAX_TOTAL_CHARS = 8_000  # Per scope. The model's total context limit is checked before every run.
SCOPES = {"none": (), "private": ("private",), "shared": ("shared",), "both": ("private", "shared")}
HEADINGS = {"private": "Eigene Merksätze", "shared": "Gemeinsame Merksätze"}

AgentID = Annotated[str, ApiPath(pattern="^system-blueprint-[1-9][0-9]{0,15}$")]
Scope = Literal["private", "shared"]


def _requested_scope(request: Request, scope: Scope = "private") -> Scope:
    if len(request.query_params.getlist("scope")) > 1 or set(request.query_params) - {"scope"}:
        raise HTTPException(422, "agent_memory_scope_invalid")
    return scope


RequestedScope = Annotated[Scope, Depends(_requested_scope)]


def _team(device: str) -> str:
    """A stable pool in this workspace for agents owned by one verified device."""
    if not device:
        raise HTTPException(403, "agent_memory_owner_required")
    return "team:" + hashlib.sha256(("mile201.agent-memory.v1\0" + device).encode()).hexdigest()


def _owner(blueprint_id: int, shared_device: str | None) -> str:
    return _team(shared_device) if shared_device is not None else f"system-blueprint-{blueprint_id}"


class AgentMemory:
    def __init__(self, database_path: Path, adapters: AdapterRegistry) -> None:
        self.path = database_path.with_name(database_path.name + ".memory.db")
        module_id = next((name for name in MODULE_IDS if name in adapters.module_ids), MODULE_IDS[0])
        client = getattr(adapters.get_loaded_module(module_id), "USMCClient", None)
        self.client = client if all(callable(getattr(client, method, None)) for method in (
            "list_agent_memory", "delete_memory_entry", "add_working"
        )) else None
        self.reason = None if self.client else "agent_memory_module_unavailable"
        self.supports_context = callable(getattr(self.client, "read_agent_context", None))
        self.context_reason = self.reason or (None if self.supports_context else "agent_memory_context_unavailable")
        self.modes = list(SCOPES) if self.supports_context else ["none", "private"] if self.client else ["none"]
        self._lock = Lock()

    def validate_mode(self, mode: str) -> None:
        if not isinstance(mode, str) or mode not in SCOPES:
            raise HTTPException(422, "agent_memory_mode_invalid")
        if mode not in self.modes:
            raise HTTPException(503, self.context_reason)

    def run_reason(self, mode: str) -> str | None:
        if mode not in SCOPES:
            return "agent_memory_mode_invalid"
        # Older installations without USMC have always run private-only agents without notes.
        return self.context_reason if mode in ("shared", "both") else None

    @contextmanager
    def _open(self, owner: str):
        """Opening an empty scope for reading must not create storage."""
        if self.client is None:
            raise HTTPException(503, self.reason)
        try:
            try:
                info = self.path.lstat()
            except FileNotFoundError:
                yield None
                return
            if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise HTTPException(503, "agent_memory_store_unavailable")
            yield self.client(db_path=self.path, agent_id=owner)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise HTTPException(503, "agent_memory_store_unavailable") from exc

    @staticmethod
    def _checked(rows: list[dict], owner: str) -> list[dict]:
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or row.get("agent_id") != owner or not isinstance(row.get("content"), str)
            for row in rows
        ):
            raise HTTPException(503, "agent_memory_scope_mismatch")
        return sorted(rows, key=lambda row: row["id"])

    def entries(self, blueprint_id: int, *, shared_device: str | None = None) -> list[dict]:
        owner = _owner(blueprint_id, shared_device)
        with self._open(owner) as client:
            rows = client.list_agent_memory(owner, "working") if client else []
            return [{"id": row["id"], "content": row["content"], "created_at": row["created_at"]}
                    for row in self._checked(rows, owner)]

    def add(self, blueprint_id: int, content: str, *, shared_device: str | None = None) -> None:
        with self._lock:
            rows = self.entries(blueprint_id, shared_device=shared_device)
            if sum(len(entry["content"]) for entry in rows) + len(content) > MAX_TOTAL_CHARS:
                raise HTTPException(409, "agent_memory_full")
            try:
                self.path.touch(mode=0o600)
            except OSError as exc:
                raise HTTPException(503, "agent_memory_store_unavailable") from exc
            owner = _owner(blueprint_id, shared_device)
            with self._open(owner) as client:
                client.add_working(content)

    def remove(self, blueprint_id: int, entry_id: int, *, shared_device: str | None = None) -> bool:
        owner = _owner(blueprint_id, shared_device)
        with self._open(owner) as client:
            return bool(client) and client.delete_memory_entry(owner, "working", entry_id)

    def clear(self, blueprint_id: int) -> None:
        """Deleting a role removes its private notes. Other agents keep their shared pool."""
        if self.client:
            for entry in self.entries(blueprint_id):
                self.remove(blueprint_id, entry["id"])

    def prompt(self, blueprint_id: int, *, device: str, mode: str) -> str:
        """Read only active working notes in the granted scopes, with no cross-scope fallback."""
        if mode == "none" or (mode == "private" and self.client is None):
            return ""
        self.validate_mode(mode)
        agent, team = f"system-blueprint-{blueprint_id}", _team(device)
        with self._open(agent) as client:
            if not client:
                return ""
            if self.supports_context:
                context = client.read_agent_context(
                    verified_agent_id=agent, verified_shared_id=team, mode=mode, working_only=True, max_items=None,
                )
            else:  # Older USMC with scoped management APIs supports only private notes.
                rows = client.list_agent_memory(agent, "working")
                context = {"private": {"working": [row for row in rows if row.get("is_active", True)]}}
            if not isinstance(context, dict) or set(context) != set(SCOPES[mode]):
                raise HTTPException(503, "agent_memory_scope_mismatch")
            parts = []
            for scope in SCOPES[mode]:
                owner = agent if scope == "private" else team
                entries = self._checked(context[scope]["working"], owner)
                if entries:
                    notes = "\n".join("- " + "\n  ".join(row["content"].splitlines()) for row in entries)
                    parts.append(f"\n\n{HEADINGS[scope]}:\n{notes}")
            return "".join(parts)


def build_agent_memory_router(store: BlueprintStore, memory: AgentMemory) -> APIRouter:
    router = APIRouter(prefix="/api/agents/{agent_id}/memory")

    def access(agent_id: str, device: str, scope: Scope, *, content: str | None = None, delete: int | None = None) -> dict:
        blueprint_id = int(agent_id.removeprefix("system-blueprint-"))
        # Serialize authorization and the USMC operation with revocation, reconfiguration and deletion.
        with store.transaction(write=True) as conn:
            profile = store.active_profile(conn, blueprint_id, device=device)
            mode = profile["memory_mode"]
            if scope not in SCOPES.get(mode, ()):
                raise HTTPException(403, "agent_memory_scope_forbidden")
            memory.validate_mode(scope)
            shared = profile["device_id"] if scope == "shared" else None
            if content is not None:
                memory.add(blueprint_id, content, shared_device=shared)
            if delete is not None and not memory.remove(blueprint_id, delete, shared_device=shared):
                raise HTTPException(404, "agent_memory_entry_not_found")
            return {"schema": MEMORY_SCHEMA, "agent_id": agent_id, "scope": scope, "memory_mode": mode,
                    "entries": memory.entries(blueprint_id, shared_device=shared),
                    "max_entry_chars": MAX_ENTRY_CHARS, "max_total_chars": MAX_TOTAL_CHARS}

    @router.get("")
    def listing(agent_id: AgentID, device: DeviceID, scope: RequestedScope) -> dict:
        return access(agent_id, device, scope)

    @router.post("", status_code=201)
    async def add(agent_id: AgentID, request: Request, device: DeviceID, scope: RequestedScope) -> dict:
        body = await _body(request)
        content = body.get("content")
        if (set(body) != {"content"} or not isinstance(content, str) or not content.strip()
                or "\0" in content or len(content) > MAX_ENTRY_CHARS):
            raise HTTPException(422, "agent_memory_content_invalid")
        return await run_in_threadpool(access, agent_id, device, scope, content=content.strip())

    @router.delete("/{entry_id}")
    def remove(agent_id: AgentID, entry_id: Annotated[int, ApiPath(ge=1, le=2**53 - 1)], device: DeviceID,
               scope: RequestedScope) -> dict:
        return access(agent_id, device, scope, delete=entry_id)

    return router
