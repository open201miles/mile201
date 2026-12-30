"""Short-lived, fenced reservations. Native tasks and external ticket keys never alias."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
import uuid

TICKET = re.compile(r"T-[0-9]{8}-[0-9]{1,20}")
MAX_NUMBER = 2**53 - 1
PAGE = 25
TABLE = """CREATE TABLE task_leases (
    resource TEXT NOT NULL PRIMARY KEY,
    device TEXT NOT NULL REFERENCES device_credentials(id),
    lease_id TEXT NOT NULL,
    fence INTEGER NOT NULL CHECK (fence > 0),
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    ttl_seconds INTEGER NOT NULL CHECK (ttl_seconds BETWEEN 60 AND 86400),
    released INTEGER NOT NULL DEFAULT 0 CHECK (released IN (0,1))
)"""


class LeaseConflict(RuntimeError):
    """No mutation is allowed for this task, owner or generation."""


def now() -> int:
    return int(time.time())


def check_schema(conn: sqlite3.Connection, version: int) -> bool:
    # Recreating a missing table would reset every fencing counter.
    entry = conn.execute("SELECT type, sql FROM sqlite_master WHERE name='task_leases'").fetchone()
    if entry is None:
        return version < 14
    if entry["type"] != "table" or entry["sql"] != TABLE:
        return False
    return version >= 14 or conn.execute("SELECT 1 FROM task_leases LIMIT 1").fetchone() is None


def _require_registered(conn: sqlite3.Connection, device: str | None) -> None:
    if not conn.execute("SELECT 1 FROM device_credentials WHERE id=? AND revoked_at IS NULL", (device,)).fetchone():
        raise LeaseConflict("task_lease_device_inactive")


def _running(conn) -> set[int]:
    # The owner label can change before the agent finishes or is interrupted.
    return {row[0] for row in conn.execute("SELECT task_id FROM device_agent_runs WHERE state='running'")}


def available(task, running: set[int]) -> bool:
    return (task["id"] not in running and task["assignee_kind"] != "agent"
            and task["status"] not in ("done", "cancelled"))


def _active(row, at: int) -> bool:
    return row is not None and not row["released"] and row["expires_at"] > at


def _lookup(conn, resource: str):
    return conn.execute("SELECT * FROM task_leases WHERE resource=?", (resource,)).fetchone()


def reserved(conn, task_id: int) -> bool:
    """A worker must never take a turn with an outstanding human reservation."""
    return _active(_lookup(conn, str(task_id)), now())


def _describe(row, resource: str, device: str, at: int, eligible: bool = True) -> dict:
    result = {"resource": resource, "state": "free" if eligible else "ineligible",
              "fence": row["fence"] if row else 0}
    if row and eligible and not row["released"]:
        result.update(
            state="active" if _active(row, at) else "expired",
            mine=row["device"] == device,
            owner=hashlib.sha256(row["device"].encode()).hexdigest()[:12],
            issued_at=row["issued_at"], expires_at=row["expires_at"], server_now=at,
        )
    return result


def describe_tasks(conn, items: list[dict], device: str) -> None:
    if not items:
        return
    ids = [str(t["id"]) for t in items]
    rows = conn.execute(f"SELECT * FROM task_leases WHERE resource IN ({','.join('?' for _ in ids)})", ids)
    by_id = {row["resource"]: row for row in rows}
    at = now()
    running = _running(conn)
    for task, key in zip(items, ids):
        task["lease"] = _describe(by_id.get(key), key, device, at, available(task, running))


def ticket_page(conn, device: str, after: str) -> dict:
    # A ticket lease is a reservation, never a new task for a background worker.
    at = now()
    rows = conn.execute(
        """SELECT * FROM task_leases WHERE resource GLOB 'T-*' AND released=0 AND expires_at>?
           AND resource>? ORDER BY resource LIMIT ?""", (at, after, PAGE + 1),
    ).fetchall()
    return {"items": [_describe(row, row["resource"], device, at) for row in rows[:PAGE]],
            "next_after": rows[PAGE - 1]["resource"] if len(rows) > PAGE else None}


def _verify(row, at: int, device: str | None, proof: tuple[str, int] | None) -> None:
    if (not _active(row, at) or device != row["device"]
            or proof != (row["lease_id"], row["fence"])):
        raise LeaseConflict("task_lease_lost")


def protect_edit(conn, task_id: int, device: str | None, proof: tuple[str, int] | None,
                 *, handoff: bool) -> None:
    """Check inside the task writer's transaction. Close on terminal edits and agent handoff."""
    key = str(task_id)
    row = _lookup(conn, key)
    at = now()
    if proof is not None or _active(row, at):
        _require_registered(conn, device)
        _verify(row, at, device, proof)
    if row and not row["released"] and (handoff or not _active(row, at)):
        # Once editing has resumed, a clock correction must never revive the old proof.
        conn.execute("UPDATE task_leases SET released=1 WHERE resource=?", (key,))


def change(conn: sqlite3.Connection, resource: str, device: str, *,
           claim: tuple[int, int | None, int | None] | None = None,
           proof: tuple[str, int] | None = None, release: bool = False) -> dict:
    """Acquire one database-wide writer slot before reading ownership or the clock."""
    conn.execute("BEGIN IMMEDIATE")
    _require_registered(conn, device)
    at = now()
    row = _lookup(conn, resource)
    if claim is not None:
        ttl, version, expected = claim
        if _active(row, at):
            raise LeaseConflict("task_lease_held")
        fence = row["fence"] if row else 0
        if not TICKET.fullmatch(resource):
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (int(resource),)).fetchone()
            if task is None:
                raise LookupError("task_not_found")
            if not available(task, _running(conn)) or version != task["version"] or expected != fence:
                raise LeaseConflict("task_lease_task_changed")
        if fence >= MAX_NUMBER:
            raise LeaseConflict("task_lease_generation_limit")
        conn.execute(
            """INSERT INTO task_leases(resource, device, lease_id, fence, issued_at, expires_at, ttl_seconds)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(resource) DO UPDATE SET device=excluded.device, lease_id=excluded.lease_id,
                 fence=excluded.fence, issued_at=excluded.issued_at, expires_at=excluded.expires_at,
                 ttl_seconds=excluded.ttl_seconds, released=0""",
            (resource, device, uuid.uuid4().hex, fence + 1, at, at + ttl, ttl),
        )
    else:
        _verify(row, at, device, proof)
        if not release and not TICKET.fullmatch(resource):
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (int(resource),)).fetchone()
            if task is None or not available(task, _running(conn)):
                raise LeaseConflict("task_lease_task_changed")
        if release:
            conn.execute("UPDATE task_leases SET released=1 WHERE resource=?", (resource,))
            return {"resource": resource, "fence": row["fence"], "state": "released"}
        if at < row["issued_at"] or row["expires_at"] - at > row["ttl_seconds"]:
            raise LeaseConflict("task_lease_clock_changed")
        conn.execute(
            "UPDATE task_leases SET expires_at=max(expires_at, ? + ttl_seconds) WHERE resource=?", (at, resource)
        )
    current = _lookup(conn, resource)
    return {**_describe(current, resource, device, at), "lease_id": current["lease_id"]}
