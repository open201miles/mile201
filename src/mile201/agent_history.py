"""Read-only agent history endpoints for the shared GUI."""

from __future__ import annotations

import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request

from mile201.db import Mile201DB
from mile201.device_auth import request_device_id
from mile201.gui_chat import CHAT_ID_PATTERN

ROUTES = (
    ("GET", "/api/agent-history/sessions"),
    ("GET", "/api/agent-history/sessions/{id}"),
    ("GET", "/api/agent-history/tasks"),
)
MAX_ID, MAX_OFFSET, MAX_STORED_MESSAGES, MAX_DETAIL_TURNS, MAX_CONTENT_CHARS = 2_147_483_647, 100_000, 1000, 100, 100_000
SAVE_LIMITS = {"max_messages": MAX_DETAIL_TURNS * 2, "max_content_chars": MAX_CONTENT_CHARS}
ArchiveFilter = Literal["all", "current", "archived"]
SourceFilter = Literal["all", "user", "buddha", "worker", "system"]
TaskStatusFilter = Literal["pending", "in_progress", "done", "blocked", "cancelled", "review"]

# Public numeric ids are derived from SQLite rowids; a VACUUM may renumber them, which is harmless because ownership is checked on every read.
_AGENT_PREFIX = "system-blueprint-"
_DB_TO_GUI = {"open": "pending", "in_progress": "in_progress", "done": "done", "blocked": "blocked", "cancelled": "cancelled", "review": "review"}
_RUN_TO_GUI = {"completed": "review", "blocked": "blocked", "interrupted": None}


def _require_device(request: Request) -> str:
    device_id = request_device_id(request)
    if not device_id:
        raise HTTPException(status_code=403, detail="gui_chat_device_required")
    return device_id


def _chat_agent_id(public_chat_id: str) -> int | None:
    match = CHAT_ID_PATTERN.fullmatch(public_chat_id)
    if match is None or not match.group(1).startswith(_AGENT_PREFIX):
        return None
    suffix = match.group(1).removeprefix(_AGENT_PREFIX)
    return int(suffix) if suffix.isdigit() and 1 <= int(suffix) <= MAX_ID else None


def _detail_payload(
    *, session_id: int, agent_id: int | None, name: str, created_at: str | None,
    updated_at: str | None, stored_message_count: int, messages: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema": "bach.chat-session.v1", "source": "session_snapshots", "snapshot_id": session_id,
        "agent_id": agent_id, "context": "global" if agent_id is None else "profile",
        "available_excerpt": True, "system_messages_included": False, "reasoning_included": False,
        "name": name, "archived": False, "created_at": created_at, "updated_at": updated_at,
        "stored_message_count": min(stored_message_count, MAX_STORED_MESSAGES), "messages": messages,
    }


def _event(
    event_id: int, task_id: int, title: str, action: str, field: str,
    changed_at: str | None, old_status: str | None, new_status: str | None, current: str | None,
) -> dict[str, Any]:
    return {
        "id": event_id, "task_id": task_id, "title": title, "action": action, "field": field,
        "changed_at": changed_at, "old_status": old_status, "new_status": new_status, "current_task_status": current,
    }


def build_agent_history_router(db: Mile201DB) -> APIRouter:
    """Create read-only endpoints backing the GUI history page."""
    router = APIRouter(prefix="/api/agent-history", tags=["agent-history"])

    @router.get("/sessions")
    def list_sessions(
        request: Request,
        offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
        limit: int = Query(default=25, ge=1, le=100),
        agent_id: int | None = Query(default=None, ge=1, le=MAX_ID),
        archive: ArchiveFilter = Query(default="all"),
        source: SourceFilter = Query(default="all"),
        problems: bool = Query(default=False),
    ) -> dict[str, Any]:
        device_id = _require_device(request)
        prefix, context_class = f"device:{device_id}:", "global" if agent_id is None else "agent-profile"
        runs: list[tuple[str, dict[str, Any]]] = []
        chats: list[tuple[int, dict[str, Any]]] = []
        if archive != "archived":
            try:
                with db._lock, db._connect() as conn:
                    if source in ("all", "worker"):
                        run_rows = conn.execute(
                            """SELECT r.rowid AS row_id, r.blueprint_id, r.state, r.result,
                                      r.started_at, r.finished_at, t.title AS task_title
                               FROM device_agent_runs r JOIN device_blueprints b ON b.id = r.blueprint_id
                               LEFT JOIN tasks t ON t.id = r.task_id
                               WHERE b.device_id = ? AND (? IS NULL OR r.blueprint_id = ?)
                                 AND (? = 0 OR r.state IN ('blocked', 'interrupted'))""",
                            (device_id, agent_id, agent_id, int(problems)),
                        ).fetchall()
                        for row in run_rows:
                            bp_id = int(row["blueprint_id"])
                            updated = row["finished_at"] or row["started_at"]
                            has_result = row["finished_at"] is not None or row["result"] is not None
                            runs.append((updated or "", {
                                "id": int(row["row_id"]) * 2 + 1, "name": row["task_title"] or "",
                                "chat_id": f"{_AGENT_PREFIX}{bp_id}", "source": "worker",
                                "context_class": context_class, "archived": False,
                                "created_at": row["started_at"], "updated_at": updated,
                                "stored_message_count": 2 if has_result else 1,
                                "failed_count": int(row["state"] in ("blocked", "interrupted")),
                                "agent_id": bp_id,
                            }))
                    if source in ("all", "user") and not problems:
                        chat_rows = conn.execute(
                            """WITH conv AS (
                                   SELECT chat_id, COUNT(*) AS turns, MAX(rowid) AS last_turn
                                   FROM gui_chat_turns WHERE substr(chat_id, 1, ?) = ? GROUP BY chat_id
                               )
                               SELECT first.rowid AS row_id, c.chat_id, c.turns, c.last_turn, first.prompt
                               FROM conv c JOIN gui_chat_turns first
                                 ON first.chat_id = c.chat_id AND first.sequence = 1""",
                            (len(prefix), prefix),
                        ).fetchall()
                        for row in chat_rows:
                            public_chat_id = row["chat_id"].removeprefix(prefix)
                            if public_chat_id.startswith("agent:"):
                                continue
                            parsed_agent = _chat_agent_id(public_chat_id)
                            if agent_id is not None and parsed_agent != agent_id:
                                continue
                            chats.append((int(row["last_turn"]), {
                                "id": int(row["row_id"]) * 2, "name": " ".join((row["prompt"] or "").split())[:100],
                                "chat_id": public_chat_id, "source": "user", "context_class": context_class,
                                "archived": False, "created_at": None, "updated_at": None,
                                "stored_message_count": min(int(row["turns"]) * 2, MAX_STORED_MESSAGES),
                                "failed_count": 0, "agent_id": parsed_agent,
                            }))
            except (sqlite3.Error, OSError) as exc:
                raise HTTPException(status_code=503, detail="agent_history_unavailable") from exc

        runs.sort(key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)
        chats.sort(key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)
        items = [entry for _, entry in runs] + [entry for _, entry in chats]
        page = items[offset : offset + limit]
        return {
            "schema": "bach.chat-sessions.v1", "source": "session_snapshots", "snapshot_type": "chat-transcript.v1",
            "agent_id": agent_id, "context": "global" if agent_id is None else "profile",
            "archive": archive, "source_filter": source, "problems": problems,
            "offset": offset, "limit": limit, "total": len(items),
            "has_more": offset + len(page) < len(items), "save_limits": dict(SAVE_LIMITS), "sessions": page,
        }

    @router.get("/sessions/{session_id}")
    def get_session(
        request: Request,
        session_id: int = Path(ge=1, le=MAX_ID),
        agent_id: int | None = Query(default=None, ge=1, le=MAX_ID),
        include_tools: bool = Query(default=False),
    ) -> dict[str, Any]:
        del include_tools
        device_id = _require_device(request)
        prefix, target_rowid = f"device:{device_id}:", session_id // 2
        try:
            with db._lock, db._connect() as conn:
                if session_id % 2 == 0:
                    first = conn.execute(
                        "SELECT chat_id, prompt FROM gui_chat_turns WHERE rowid = ? AND sequence = 1", (target_rowid,),
                    ).fetchone()
                    if first is None or not first["chat_id"].startswith(prefix):
                        raise HTTPException(status_code=404, detail="session_not_found")
                    public_chat_id = first["chat_id"].removeprefix(prefix)
                    if public_chat_id.startswith("agent:") or (agent_id is not None and _chat_agent_id(public_chat_id) != agent_id):
                        raise HTTPException(status_code=404, detail="session_not_found")
                    turns = int(conn.execute("SELECT COUNT(*) FROM gui_chat_turns WHERE chat_id = ?", (first["chat_id"],)).fetchone()[0])
                    rows = conn.execute(
                        """SELECT prompt, answer FROM (
                               SELECT sequence, prompt, answer FROM gui_chat_turns
                               WHERE chat_id = ? ORDER BY sequence DESC LIMIT ?
                           ) ORDER BY sequence ASC""",
                        (first["chat_id"], MAX_DETAIL_TURNS),
                    ).fetchall()
                    messages: list[dict[str, Any]] = []
                    for row in rows:
                        messages.append({"index": len(messages), "role": "user", "content": row["prompt"][:MAX_CONTENT_CHARS]})
                        messages.append({"index": len(messages), "role": "assistant", "content": row["answer"][:MAX_CONTENT_CHARS]})
                    return _detail_payload(
                        session_id=session_id, agent_id=agent_id, name=" ".join((first["prompt"] or "").split())[:100],
                        created_at=None, updated_at=None, stored_message_count=turns * 2, messages=messages,
                    )

                row = conn.execute(
                    """SELECT r.blueprint_id, r.task_id, r.state, r.result,
                              r.started_at, r.finished_at, t.title AS task_title
                       FROM device_agent_runs r JOIN device_blueprints b ON b.id = r.blueprint_id
                       LEFT JOIN tasks t ON t.id = r.task_id
                       WHERE r.rowid = ? AND b.device_id = ? AND (? IS NULL OR r.blueprint_id = ?)""",
                    (target_rowid, device_id, agent_id, agent_id),
                ).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="session_not_found")
                messages = [{"index": 0, "role": "user", "content": (row["task_title"] or "")[:MAX_CONTENT_CHARS]}]
                if row["finished_at"] is not None or row["result"] is not None:
                    entry: dict[str, Any] = {"index": 1, "role": "assistant", "content": (row["result"] or "")[:MAX_CONTENT_CHARS]}
                    if row["state"] in ("blocked", "interrupted"):
                        entry["answer_status"] = "failed"
                    elif row["state"] == "completed":
                        entry["completed_task_ids"] = [int(row["task_id"])]
                    messages.append(entry)
                return _detail_payload(
                    session_id=session_id, agent_id=agent_id, name=row["task_title"] or "",
                    created_at=row["started_at"], updated_at=row["finished_at"] or row["started_at"],
                    stored_message_count=len(messages), messages=messages,
                )
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(status_code=503, detail="agent_history_unavailable") from exc

    @router.get("/tasks")
    def list_task_events(
        offset: int = Query(default=0, ge=0, le=MAX_OFFSET),
        limit: int = Query(default=25, ge=1, le=100),
        task_id: int | None = Query(default=None, ge=1, le=MAX_ID),
        status: TaskStatusFilter | None = Query(default=None),
    ) -> dict[str, Any]:
        db_status = "open" if status == "pending" else status
        events: list[dict[str, Any]] = []
        seen_ts: dict[int, set[str]] = {}
        try:
            with db._lock, db._connect() as conn:
                run_rows = conn.execute(
                    """SELECT r.rowid AS row_id, r.task_id, r.state, r.started_at, r.finished_at,
                              t.title AS task_title, t.status AS task_status
                       FROM device_agent_runs r JOIN tasks t ON t.id = r.task_id
                       WHERE (? IS NULL OR r.task_id = ?) AND (? IS NULL OR t.status = ?)""",
                    (task_id, task_id, db_status, db_status),
                ).fetchall()
                for row in run_rows:
                    tid, current = int(row["task_id"]), _DB_TO_GUI.get(row["task_status"])
                    if row["started_at"]:
                        seen_ts.setdefault(tid, set()).add(row["started_at"])
                        events.append(_event(int(row["row_id"]) * 4 + 2, tid, row["task_title"], "lease_acquire", "status", row["started_at"], None, "in_progress", current))
                    if row["finished_at"]:
                        seen_ts.setdefault(tid, set()).add(row["finished_at"])
                        events.append(_event(int(row["row_id"]) * 4 + 3, tid, row["task_title"], "lease_release", "status", row["finished_at"], "in_progress", _RUN_TO_GUI.get(row["state"]), current))
                task_rows = conn.execute(
                    "SELECT id, title, status, updated_at FROM tasks WHERE (? IS NULL OR id = ?) AND (? IS NULL OR status = ?)",
                    (task_id, task_id, db_status, db_status),
                ).fetchall()
                for row in task_rows:
                    tid = int(row["id"])
                    if row["updated_at"] not in seen_ts.get(tid, ()):
                        events.append(_event(tid * 4 + 1, tid, row["title"], "lease_update", "task", row["updated_at"], None, None, _DB_TO_GUI.get(row["status"])))
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(status_code=503, detail="agent_history_unavailable") from exc

        events.sort(key=lambda item: (item["changed_at"] or "", item["id"]), reverse=True)
        page = events[offset : offset + limit]
        return {
            "schema": "bach.task-history.v1", "source": "task_history",
            "actors_included": False, "content_changes_included": False,
            "offset": offset, "limit": limit, "total": len(events),
            "has_more": offset + len(page) < len(events), "events": page,
        }

    return router
