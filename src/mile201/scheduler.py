"""Workspace adapter for the public scheduler configuration API."""

from __future__ import annotations

import json
import re
import sqlite3
import stat
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from mile201 import scheduled_maintenance as maintenance
from mile201.adapters import _LEGACY_NAMESPACE, AdapterRegistry
from mile201.device_auth import request_device_id

PACKAGE = f"{_LEGACY_NAMESPACE}-scheduler"
MODULE_IDS = ("201miles-scheduler", PACKAGE)  # Default catalog, marker profile.
VERSION = "0.3.7"
SAFE_EXECUTOR = "noop"  # Stored, never run.
AGENT_EXECUTOR = "agent"  # Gives an agent a task at each appointment, see routines.py.
MIN_AGENT_INTERVAL = 300  # As long as one run may take.
TIMED_SCHEDULES = {
    "once": ({"kind", "at"}, set()),
    "daily": ({"kind", "time"}, {"timezone"}),
    "interval": ({"kind", "seconds"}, set()),
    "cron": ({"kind", "expression"}, {"timezone"}),
}
LOCAL_CREDENTIAL = re.compile(r"m201[dp]_[A-Za-z0-9_-]{43}")


class SchedulerUnavailable(RuntimeError):
    """Only bounded reason codes are passed through to the host."""


class SchedulerConfiguration:
    def __init__(self, database_path: Path, adapters: AdapterRegistry) -> None:
        self.path = database_path.with_suffix(".scheduler.db")
        self.routines = None  # Set where agents can run. Without it schedules are stored and not run.
        module_id = next((name for name in MODULE_IDS if name in adapters.module_ids), MODULE_IDS[0])
        self.module = adapters.get_loaded_module(module_id)
        if self.module is None:
            self.module_reason = "scheduler_module_unavailable"
        elif getattr(self.module, "__version__", None) != VERSION or not all(
            callable(getattr(self.module, name, None))
            for name in ("SchedulerStore", "execute_trigger_request", "TriggerProjectionError", "SchedulerService",
                         "ExecutorRegistry", "ExecutionResult", "AgentTriggers")
        ):
            self.module_reason = "scheduler_module_incompatible"
        else:
            self.module_reason = None
            try:
                self.store(provision=True).init()
            except (SchedulerUnavailable, sqlite3.Error, OSError):
                pass  # status() and every request report the bounded reason; the host still starts.

        self.maintenance = maintenance.ScheduledMaintenance(database_path, self.module, self.store)

    def store(self, *, provision: bool = False):
        if self.module_reason:
            raise SchedulerUnavailable(self.module_reason)
        try:
            try:
                details = self.path.lstat()
            except FileNotFoundError:
                if not provision:
                    raise SchedulerUnavailable("scheduler_store_missing") from None
            else:
                if not stat.S_ISREG(details.st_mode) or (
                    getattr(details, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    raise SchedulerUnavailable("scheduler_store_not_regular")
            return self.module.SchedulerStore(self.path)
        except OSError as exc:
            raise SchedulerUnavailable("scheduler_store_unavailable") from exc

    def _project(self, store, operation, *, identifier=None, body=None, agent_id=None, credentials=()) -> dict:
        response = self.module.execute_trigger_request(
            store, operation, identifier=identifier, payload=body, agent_id=agent_id,
            registered_executors=(SAFE_EXECUTOR, AGENT_EXECUTOR, maintenance.EXECUTOR), transport_credentials=credentials,
        )
        values = response["triggers"] if operation == "list" else [response["trigger"]]
        for value in values:
            try:
                _assert_configuration(value)
                _reject_credential(value)
            except HTTPException as exc:
                raise SchedulerUnavailable("scheduler_store_contains_unsupported_definition") from exc
        return response

    def status(self) -> dict[str, Any]:
        appointments = {}
        try:
            store = self.store()
            self._project(store, "list")
            if self.routines:
                appointments = self.routines.overview(store)
        except SchedulerUnavailable as exc:
            reason = str(exc)
        except (self.module.TriggerProjectionError, sqlite3.Error):
            reason = "scheduler_store_unavailable"
        else:
            reason = None
        offer = self.maintenance.offer() if self.routines and reason is None else None
        executors = [SAFE_EXECUTOR, *([AGENT_EXECUTOR] if self.routines else [])]
        if offer and not offer["reason_code"]:
            executors.append(maintenance.EXECUTOR)
        return {
            "provider": PACKAGE,
            "version": VERSION if self.module_reason is None else None,
            "state": "available" if reason is None else "unavailable",
            "reason_code": reason,
            "execution_enabled": reason is None and self.routines is not None,
            "execution_reason_code": "scheduler_round_failed" if self.routines and self.routines.failed else None,
            "supported_executors": executors,
            "maintenance": [offer] if offer else [],
            "appointments": appointments,
            "supported_schedules": list(TIMED_SCHEDULES),
        }

    def require_paused(self, blueprint_id: int) -> None:
        """Check the scheduler under the same host writer lock as trigger edits and role switches."""
        unavailable = HTTPException(503, "agent_schedule_check_unavailable")
        if self.module_reason is not None:
            try:
                self.path.lstat()
            except FileNotFoundError:
                return  # A workspace without a scheduler or any schedule store.
            except OSError as exc:
                raise unavailable from exc
            raise unavailable
        try:
            store = self.store()
            triggers = self._project(store, "list", agent_id=f"system-blueprint-{blueprint_id}")["triggers"]
            with store.read_connection() as conn:
                for item in triggers:
                    if item["executor"] != AGENT_EXECUTOR or item["deleted"]:
                        continue
                    # A once job is marked exhausted on claim, before its task has been saved.
                    job = conn.execute(
                        """SELECT j.exhausted, EXISTS (SELECT 1 FROM runs r WHERE r.job_id=j.id
                           AND r.status IN ('claimed','running')) AS pending
                           FROM jobs j JOIN agent_trigger_jobs m ON m.job_id=j.id
                           WHERE m.definition_id=? AND m.revision=?""", (item["id"], item["revision"]),
                    ).fetchone()
                    if job is None:
                        raise unavailable
                    if job["pending"] or (item["enabled"] and not (
                            item["schedule"]["kind"] == "once" and job["exhausted"])):
                        raise HTTPException(409, "agent_schedule_active")
        except (SchedulerUnavailable, self.module.TriggerProjectionError, sqlite3.Error, OSError) as exc:
            raise unavailable from exc

    def active_trigger(self, identifier: str, blueprint_id: int) -> dict | None:
        if self.module_reason is not None:
            return None
        try:
            item = self._project(self.store(), "get", identifier=identifier)["trigger"]
        except (SchedulerUnavailable, self.module.TriggerProjectionError, sqlite3.Error, OSError):
            return None
        if (item["executor"] == AGENT_EXECUTOR and item["enabled"] and not item["deleted"]
                and item["agent_id"] == f"system-blueprint-{blueprint_id}"):
            return item
        return None

    def request(self, operation: str, *, identifier=None, body=None, agent_id=None, device: str, credential: str) -> dict:
        try:
            store = self.store()
            # The scheduler owns a separate database. Serialize its writes with profile changes across hosts.
            writing = self.routines is not None and operation in ("create", "update", "delete")
            changing = self.routines is not None and operation in ("update", "delete")
            with self.routines.changing if changing else nullcontext():
                if changing and operation == "update" and isinstance(body, dict):
                    changes = body.get("changes")
                    if isinstance(changes, dict) and changes != {"enabled": False}:
                        current = self._project(store, "get", identifier=identifier, credentials=(credential,))["trigger"]
                        with self.routines.runs.store.transaction() as view:
                            self._check(view, device, {**current, **changes}, previous=current)
                        self.routines.before_change(store)
                with self.routines.runs.store.transaction(write=True) if writing else nullcontext() as conn:
                    if operation == "create":
                        self._check(conn, device, body)
                    if operation in ("update", "delete"):
                        current = self._project(store, "get", identifier=identifier, credentials=(credential,))["trigger"]
                        changes = body.get("changes") if operation == "update" else None
                        if isinstance(changes, dict) and changes != {"enabled": False}:  # Pausing needs no agent.
                            self._check(conn, device, {**current, **changes}, previous=current)
                    return self._project(
                        store, operation, identifier=identifier, body=body, agent_id=agent_id, credentials=(credential,),
                    )
        except SchedulerUnavailable as exc:
            raise _error(503, "unavailable", str(exc)) from exc
        except self.module.TriggerProjectionError as exc:
            raise HTTPException(exc.status, exc.detail()) from exc

    def _crowded(self, schedule) -> bool:
        """Whether a cron expression names minutes closer together than agents may start."""
        if not isinstance(schedule, dict) or schedule.get("kind") != "cron":
            return False
        try:
            minutes = sorted(self.module.schedules._field_values(schedule["expression"].split()[0], 0, 59))
        except (ValueError, IndexError):
            return False  # The module names what is wrong with the expression.
        gaps = [later - earlier for earlier, later in zip(minutes, [*minutes[1:], minutes[0] + 60])]
        return min(gaps) * 60 < MIN_AGENT_INTERVAL

    def _check(self, conn, device: str, config: dict, *, previous: dict | None = None) -> None:
        _assert_configuration(config)
        action = config.get("executor")
        if previous and action != previous["executor"] and maintenance.EXECUTOR in (action, previous["executor"]):
            raise _error(422, "invalid", "schedule_action_not_supported")
        if action in (AGENT_EXECUTOR, maintenance.EXECUTOR):
            if self._crowded(config.get("schedule")):
                raise _error(422, "invalid", "schedule_interval_too_short")
            if self.routines is None:
                raise _error(422, "invalid", "schedule_action_not_supported")
            if action == maintenance.EXECUTOR:
                if reason := self.maintenance.reason(config):
                    raise _error(409, "conflict", reason)
            else:
                self.routines.check_agent(conn, device, config.get("agent_id"))


def _error(status: int, state: str, reason: str) -> HTTPException:
    return HTTPException(status, {"schema": "bach.agent-triggers.error.v1", "state": state, "reason_code": reason})


def _reject_credential(value) -> None:
    try:
        serialized = json.dumps(value)
    except RecursionError as exc:
        raise _error(422, "invalid", "invalid_json") from exc
    if LOCAL_CREDENTIAL.search(serialized):
        raise _error(422, "invalid", "credential_in_payload")


def _is_order(payload) -> bool:
    """What an agent is to do at each appointment."""
    if not isinstance(payload, dict) or not {"title", "text"} <= payload.keys() <= {"title", "text", "include_tasks"}:
        return False
    return type(payload.get("include_tasks", False)) is bool and all(
        isinstance(payload[key], str) and payload[key].strip() and len(payload[key]) <= limit and "\0" not in payload[key]
        for key, limit in (("title", 160), ("text", 4_000)))


def _assert_configuration(config: dict) -> None:
    executor, payload = config.get("executor", SAFE_EXECUTOR), config.get("payload", {})
    if config.get("authorities", []) != [] or not (
            executor == SAFE_EXECUTOR and payload == {} or executor == AGENT_EXECUTOR and _is_order(payload)
            or maintenance.valid_order(config)):
        raise _error(422, "invalid", "schedule_action_not_supported")
    if "schedule" not in config:
        return
    schedule = config["schedule"]
    kind = schedule.get("kind") if isinstance(schedule, dict) else None
    if not isinstance(kind, str) or kind not in TIMED_SCHEDULES:
        raise _error(422, "invalid", "schedule_kind_not_supported")
    required, optional = TIMED_SCHEDULES[kind]
    if not required <= schedule.keys() <= required | optional:
        raise _error(422, "invalid", "invalid_schedule_fields")
    for key, value in schedule.items():
        if key == "seconds":
            minimum = MIN_AGENT_INTERVAL if executor in (AGENT_EXECUTOR, maintenance.EXECUTOR) else 1
            valid = type(value) is int and minimum <= value <= 315_576_000
        else:
            valid = isinstance(value, str) and 1 <= len(value) <= 120
        if not valid:
            raise _error(422, "invalid", "invalid_schedule_value")
    if "timezone" in schedule:
        try:
            ZoneInfo(schedule["timezone"])
        except (ValueError, OSError, ZoneInfoNotFoundError) as exc:  # OSError: a region folder such as "Europe"
            raise _error(422, "invalid", "invalid_schedule_timezone") from exc


async def _body(request: Request) -> dict:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise _error(415, "invalid", "json_required")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 8192:
            raise _error(413, "invalid", "payload_too_large")
        data.extend(chunk)
    try:
        value = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise _error(422, "invalid", "invalid_json") from exc
    if not isinstance(value, dict):
        raise _error(422, "invalid", "object_required")
    _reject_credential(value)
    return value


def build_scheduler_router(scheduler: SchedulerConfiguration) -> APIRouter:
    def require_device(request: Request) -> None:
        if request_device_id(request) is None:
            raise HTTPException(401, "device_credential_required")

    router = APIRouter(dependencies=[Depends(require_device)])

    def project(request: Request, operation: str, **fields) -> dict:
        # The device-auth middleware has already verified the exact Bearer credential.
        credential = request.headers["authorization"].removeprefix("Bearer ")
        _reject_credential(fields)
        return scheduler.request(operation, device=request_device_id(request), credential=credential, **fields)

    @router.get("/api/scheduler/status")
    def scheduler_status() -> dict:
        return scheduler.status()

    @router.get("/api/agent-triggers")
    def list_triggers(request: Request, agent_id: str | None = None) -> dict:
        return project(request, "list", agent_id=agent_id)

    @router.get("/api/agent-triggers/{identifier:path}")
    def get_trigger(request: Request, identifier: str) -> dict:
        return project(request, "get", identifier=identifier)

    @router.post("/api/agent-triggers", status_code=201)
    async def create_trigger(request: Request) -> dict:
        body = await _body(request)
        return await run_in_threadpool(project, request, "create", identifier=body.get("id"), body=body)

    @router.put("/api/agent-triggers/{identifier:path}")
    async def update_trigger(request: Request, identifier: str) -> dict:
        body = await _body(request)
        return await run_in_threadpool(project, request, "update", identifier=identifier, body=body)

    @router.delete("/api/agent-triggers/{identifier:path}")
    async def delete_trigger(request: Request, identifier: str) -> dict:
        body = await _body(request)
        return await run_in_threadpool(project, request, "delete", identifier=identifier, body=body)

    return router
