"""Read-only maintenance status endpoints for the shared GUI (/maintenance)."""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from mile201.agent_memory import AgentMemory
from mile201.db import _utc_now
from mile201.routines import Routines
from mile201.scheduler import SchedulerConfiguration, SchedulerUnavailable
from mile201.snapshot_status import BACKUP_MISSING as BACKUP_MISSING
from mile201.snapshot_status import snapshot_status

log = logging.getLogger(__name__)

MEMORY_SCHEMA = "mile201.cognitive-state.v1"
DAEMON_SCHEMA = "mile201.daemon-status.v1"
WARTUNG_SCHEMA = "mile201.wartung-status.v1"
_SAFE_RUN_STATUSES = frozenset({
    "succeeded", "failed", "running", "claimed", "pending", "cancelled", "skipped",
})


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


class Maintenance:
    """Bounded, read-only aggregation over USMC memory counts and scheduler state."""

    def __init__(
        self,
        memory: AgentMemory,
        scheduler: SchedulerConfiguration,
        routines: Routines | None = None,
        database: Path | None = None,
    ) -> None:
        self.memory = memory
        self.scheduler = scheduler
        self.routines = routines
        self.database = database

    def _memory_client_class(self) -> Any:
        client = self.memory.client
        if client is None:
            return None
        return client

    @property
    def memory_reason(self) -> str | None:
        client = self._memory_client_class()
        if client is None:
            return "memory_provider_not_configured"
        if not callable(getattr(client, "get_status", None)):
            return "memory_status_unavailable"
        try:
            info = self.memory.path.lstat()
        except FileNotFoundError:
            return "memory_store_not_initialized"
        except OSError:
            return "memory_store_unavailable"
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return "memory_store_unavailable"
        return None

    def cognitive_state(self) -> dict[str, Any]:
        """Return workspace-wide USMC entry counts without exposing paths or identities."""
        base: dict[str, Any] = {
            "schema": MEMORY_SCHEMA,
            "availability": "unavailable",
            "source": "usmc",
            "scope": "workspace_totals",
            "observed_at": _utc_now(),
            "error": None,
            "langzeit_gedaechtnis": None,
        }
        reason = self.memory_reason
        if reason is not None:
            return {**base, "error": reason}
        try:
            client = self._memory_client_class()(db_path=self.memory.path, agent_id="mile201-status")
            raw = client.get_status()
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
            log.warning("USMC maintenance status unavailable: %s", type(exc).__name__)
            return {**base, "error": "memory_status_unavailable"}
        if not isinstance(raw, dict):
            return {**base, "error": "memory_status_invalid"}
        facts = _non_negative_int(raw.get("facts_count"))
        lessons = _non_negative_int(raw.get("lessons_count"))
        working = _non_negative_int(raw.get("working_count"))
        sessions = _non_negative_int(raw.get("sessions_count"))
        if None in (facts, lessons, working, sessions):
            return {**base, "error": "memory_status_invalid"}
        return {
            **base,
            "availability": "available",
            "langzeit_gedaechtnis": {
                "facts": {"count": facts},
                "lessons": {"count": lessons},
                "working": {"count": working},
                "sessions": {"count": sessions},
            },
        }

    def daemon_status(self) -> dict[str, Any]:
        """Return sanitized scheduler loop and run statistics without prompts or payloads."""
        info = self.scheduler.status()
        if info["state"] != "available":
            raise HTTPException(status_code=503, detail=info["reason_code"] or "scheduler_unavailable")
        try:
            store = self.scheduler.store()
            jobs = store.list_jobs()
            today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            with store.read_connection() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM runs WHERE scheduled_for LIKE ?",
                    (f"{today_prefix}%",),
                ).fetchone()
                runs_today = int(row[0]) if row else 0
                recent = conn.execute(
                    "SELECT scheduled_for, status FROM runs ORDER BY scheduled_for DESC, attempt DESC LIMIT 5"
                ).fetchall()
        except SchedulerUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
            log.warning("Scheduler maintenance status unavailable: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="scheduler_store_unavailable") from exc

        total_jobs = len(jobs)
        active_jobs = 0
        for job in jobs:
            entry = dict(job) if hasattr(job, "keys") else job
            if isinstance(entry, dict) and bool(entry.get("enabled", True)) and not bool(entry.get("exhausted", False)):
                active_jobs += 1
        thread = getattr(self.routines, "_thread", None) if self.routines is not None else None
        closed = getattr(self.routines, "_closed", None) if self.routines is not None else None
        loop_alive = bool(
            thread is not None
            and callable(getattr(thread, "is_alive", None))
            and thread.is_alive()
            and (closed is None or not closed.is_set())
        )
        running = bool(info.get("execution_enabled") and loop_alive)
        last_runs: list[dict[str, Any]] = []
        for idx, run in enumerate(recent, start=1):
            raw_scheduled, raw_status_val = run[0], run[1]
            scheduled_for = raw_scheduled if isinstance(raw_scheduled, str) else None
            raw_status = str(raw_status_val).lower() if raw_status_val is not None else ""
            safe_status = raw_status if raw_status in _SAFE_RUN_STATUSES else "unknown"
            last_runs.append({
                "name": f"schedule-{idx}",
                "result": safe_status,
                "scheduled_for": scheduled_for if scheduled_for and len(scheduled_for) <= 40 else None,
            })
        return {
            "schema": DAEMON_SCHEMA,
            "availability": "available",
            "observed_at": _utc_now(),
            "running": running,
            "pid": os.getpid() if running else None,
            "identity": "verified" if running else None,
            "execution_enabled": bool(info.get("execution_enabled")),
            "execution_reason_code": info.get("execution_reason_code"),
            "stats": {
                "active_jobs": active_jobs,
                "total_jobs": total_jobs,
                "runs_today": runs_today,
            },
            "last_runs": last_runs,
        }

    def wartung_status(self) -> dict[str, Any]:
        """Read only explicitly configured snapshot receipts, without exposing local paths."""
        backup, error = snapshot_status(self.database)
        return {
            "schema": WARTUNG_SCHEMA,
            "availability": "available" if backup is not None else "unavailable",
            "observed_at": _utc_now(),
            "error": error,
            "backup": backup,
        }


def build_maintenance_router(maintenance: Maintenance) -> APIRouter:
    router = APIRouter()

    @router.get("/api/memory/cognitive-state")
    def memory_cognitive_state() -> dict[str, Any]:
        return maintenance.cognitive_state()

    @router.get("/api/daemon/status")
    def daemon_status() -> dict[str, Any]:
        return maintenance.daemon_status()

    @router.get("/api/wartung/status")
    def wartung_status() -> dict[str, Any]:
        return maintenance.wartung_status()

    return router
