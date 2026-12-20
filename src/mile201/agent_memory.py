"""What an agent always knows: short notes a paired device writes, stored with the public USMC library.

The agent reads its notes at every run and cannot change them. Each agent sees only its own.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from fastapi import Path as ApiPath
from starlette.concurrency import run_in_threadpool

from mile201.adapters import AdapterRegistry
from mile201.blueprints import BlueprintStore, DeviceID, _body

MEMORY_SCHEMA = "mile201.agent-memory.v1"
MODULE_IDS = ("usmc", "USMC")  # Default catalog, marker profile.
MAX_ENTRY_CHARS = 1_000
MAX_TOTAL_CHARS = 8_000  # The notes travel with every prompt, so they must leave room for the task.

AgentID = Annotated[str, ApiPath(pattern="^system-blueprint-[1-9][0-9]{0,15}$")]


class AgentMemory:
    def __init__(self, database_path: Path, adapters: AdapterRegistry) -> None:
        self.path = database_path.with_name(database_path.name + ".memory.db")
        module_id = next((name for name in MODULE_IDS if name in adapters.module_ids), MODULE_IDS[0])
        client = getattr(adapters.get_loaded_module(module_id), "USMCClient", None)
        self.client = client if hasattr(client, "delete_memory_entry") else None
        self.reason = None if self.client else "agent_memory_module_unavailable"
        self._lock = Lock()

    @contextmanager
    def _open(self, blueprint_id: int):
        """The agent's USMC client, or None while nothing was ever saved: reading creates no file."""
        if self.client is None:
            raise HTTPException(503, self.reason)
        agent_id = f"system-blueprint-{blueprint_id}"
        try:
            yield (self.client(self.path, agent_id=agent_id) if self.path.exists() else None), agent_id
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "agent_memory_store_unavailable") from exc

    def entries(self, blueprint_id: int) -> list[dict]:
        with self._open(blueprint_id) as (client, agent_id):
            rows = client.list_agent_memory(agent_id, "working") if client else []
        return [{"id": row["id"], "content": row["content"], "created_at": row["created_at"]}
                for row in sorted(rows, key=lambda row: row["id"])]

    def add(self, blueprint_id: int, content: str) -> None:
        with self._lock:  # Two saves at once must not pass the limit together.
            if sum(len(entry["content"]) for entry in self.entries(blueprint_id)) + len(content) > MAX_TOTAL_CHARS:
                raise HTTPException(409, "agent_memory_full")
            try:
                self.path.touch(mode=0o600)
            except OSError as exc:
                raise HTTPException(503, "agent_memory_store_unavailable") from exc
            with self._open(blueprint_id) as (client, _agent_id):
                client.add_working(content)

    def remove(self, blueprint_id: int, entry_id: int) -> bool:
        with self._open(blueprint_id) as (client, agent_id):
            return bool(client) and client.delete_memory_entry(agent_id, "working", entry_id)

    def clear(self, blueprint_id: int) -> None:
        if self.client:
            for entry in self.entries(blueprint_id):
                self.remove(blueprint_id, entry["id"])

    def prompt(self, blueprint_id: int) -> str:
        """The notes as an addition to the role prompt, empty without notes."""
        notes = "\n".join(f"- {entry['content']}" for entry in self.entries(blueprint_id)) if self.client else ""
        return f"\n\nDas sollst du dir immer merken:\n{notes}" if notes else ""


def build_agent_memory_router(store: BlueprintStore, memory: AgentMemory) -> APIRouter:
    router = APIRouter(prefix="/api/agents/{agent_id}/memory")

    def owned(agent_id: str, device: str) -> int:
        blueprint_id = int(agent_id.removeprefix("system-blueprint-"))
        with store.transaction() as conn:
            store.find(conn, device, blueprint_id=blueprint_id)
        return blueprint_id

    def view(blueprint_id: int) -> dict:
        return {"schema": MEMORY_SCHEMA, "agent_id": f"system-blueprint-{blueprint_id}",
                "entries": memory.entries(blueprint_id),
                "max_entry_chars": MAX_ENTRY_CHARS, "max_total_chars": MAX_TOTAL_CHARS}

    @router.get("")
    def listing(agent_id: AgentID, device: DeviceID) -> dict:
        return view(owned(agent_id, device))

    @router.post("", status_code=201)
    async def add(agent_id: AgentID, request: Request, device: DeviceID) -> dict:
        content = (await _body(request)).get("content")
        if not isinstance(content, str) or not content.strip() or "\0" in content or len(content) > MAX_ENTRY_CHARS:
            raise HTTPException(422, "agent_memory_content_invalid")

        def save() -> dict:
            blueprint_id = owned(agent_id, device)
            memory.add(blueprint_id, content.strip())
            return view(blueprint_id)

        return await run_in_threadpool(save)

    @router.delete("/{entry_id}")
    def remove(agent_id: AgentID, entry_id: Annotated[int, ApiPath(ge=1, le=2**53 - 1)], device: DeviceID) -> dict:
        blueprint_id = owned(agent_id, device)
        if not memory.remove(blueprint_id, entry_id):
            raise HTTPException(404, "agent_memory_entry_not_found")
        return view(blueprint_id)

    return router
