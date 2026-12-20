"""Workspace adapter for the public scheduler configuration API."""

from __future__ import annotations

import json
import re
import sqlite3
import stat
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from mile201.adapters import _LEGACY_NAMESPACE, AdapterRegistry
from mile201.device_auth import request_device_id

PACKAGE = f"{_LEGACY_NAMESPACE}-scheduler"
MODULE_IDS = ("201miles-scheduler", PACKAGE)  # Default catalog, marker profile.
VERSION = "0.3.7"
SAFE_EXECUTOR = "noop"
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
        module_id = next((name for name in MODULE_IDS if name in adapters.module_ids), MODULE_IDS[0])
        self.module = adapters.get_loaded_module(module_id)
        if self.module is None:
            self.module_reason = "scheduler_module_unavailable"
        elif getattr(self.module, "__version__", None) != VERSION or not all(
            callable(getattr(self.module, name, None))
            for name in ("SchedulerStore", "execute_trigger_request", "TriggerProjectionError")
        ):
            self.module_reason = "scheduler_module_incompatible"
        else:
            self.module_reason = None
            try:
                self._store(provision=True).init()
            except (SchedulerUnavailable, sqlite3.Error, OSError):
                pass  # status() and every request report the bounded reason; the host still starts.

    def _store(self, *, provision: bool = False):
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
            registered_executors=(SAFE_EXECUTOR,), transport_credentials=credentials,
        )
        values = response["triggers"] if operation == "list" else [response["trigger"]]
        for value in values:
            try:
                _assert_timed_configuration(value)
                _reject_credential(value)
            except HTTPException as exc:
                raise SchedulerUnavailable("scheduler_store_contains_unsupported_definition") from exc
        return response

    def status(self) -> dict[str, Any]:
        try:
            self._project(self._store(), "list")
        except SchedulerUnavailable as exc:
            reason = str(exc)
        except self.module.TriggerProjectionError:
            reason = "scheduler_store_unavailable"
        else:
            reason = None
        return {
            "provider": PACKAGE,
            "version": VERSION if self.module_reason is None else None,
            "state": "available" if reason is None else "unavailable",
            "reason_code": reason,
            "execution_enabled": False,
            "worker_started": False,
            "supported_executor": SAFE_EXECUTOR,
            "supported_schedules": list(TIMED_SCHEDULES),
        }

    def request(self, operation: str, *, identifier=None, body=None, agent_id=None, credential: str) -> dict:
        try:
            store = self._store()
            if operation in ("update", "delete"):
                self._project(store, "get", identifier=identifier, credentials=(credential,))
            return self._project(
                store, operation, identifier=identifier, body=body, agent_id=agent_id, credentials=(credential,),
            )
        except SchedulerUnavailable as exc:
            raise _error(503, "unavailable", str(exc)) from exc
        except self.module.TriggerProjectionError as exc:
            raise HTTPException(exc.status, exc.detail()) from exc


def _error(status: int, state: str, reason: str) -> HTTPException:
    return HTTPException(status, {"schema": "bach.agent-triggers.error.v1", "state": state, "reason_code": reason})


def _reject_credential(value) -> None:
    try:
        serialized = json.dumps(value)
    except RecursionError as exc:
        raise _error(422, "invalid", "invalid_json") from exc
    if LOCAL_CREDENTIAL.search(serialized):
        raise _error(422, "invalid", "credential_in_payload")


def _assert_timed_configuration(config: dict) -> None:
    if ("executor" in config and config["executor"] != SAFE_EXECUTOR
            or "payload" in config and config["payload"] != {}
            or "authorities" in config and config["authorities"] != []):
        raise _error(422, "invalid", "only_noop_without_payload_or_authorities")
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
            valid = type(value) is int and 1 <= value <= 315_576_000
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
        return scheduler.request(operation, credential=credential, **fields)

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
        _assert_timed_configuration(body)
        return await run_in_threadpool(project, request, "create", identifier=body.get("id"), body=body)

    @router.put("/api/agent-triggers/{identifier:path}")
    async def update_trigger(request: Request, identifier: str) -> dict:
        body = await _body(request)
        if isinstance(body.get("changes"), dict):
            _assert_timed_configuration(body["changes"])
        return await run_in_threadpool(project, request, "update", identifier=identifier, body=body)

    @router.delete("/api/agent-triggers/{identifier:path}")
    async def delete_trigger(request: Request, identifier: str) -> dict:
        body = await _body(request)
        return await run_in_threadpool(project, request, "delete", identifier=identifier, body=body)

    return router
