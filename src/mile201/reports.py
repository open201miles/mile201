"""Report drafts through the optional report-forge host. Local mode only, switched off unless configured."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import Future
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from mile201.device_auth import request_device_id

ENABLED_ENV = "MILE201_REPORTS_ENABLED"
# The provider name is trusted host configuration, never request data.
PROVIDER_ENV = "MILE201_REPORT_PROVIDER"
TIMEOUT_ENV = "MILE201_REPORT_TIMEOUT"
# Load results that mean "there is no usable provider here".
_NOT_SET_UP = {
    "provider_missing", "provider_ambiguous", "provider_invalid", "provider_unavailable", "host_port_unavailable",
}


class NotSetUp(Exception):
    pass


class ReportRuns:
    """One provider instance on its own event loop, so that a slow call never stalls the server.

    A call that outlives the timeout keeps running. A started finish is remembered by run ID: asking again
    waits for the same call instead of starting a second report.
    """

    def __init__(self) -> None:
        self.enabled = os.environ.get(ENABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}
        self.provider_name = os.environ.get(PROVIDER_ENV, "").strip()
        self.timeout = float(os.environ.get(TIMEOUT_ENV) or 30)
        self.finishing: dict[str, Future] = {}
        self._host: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()

    def submit(self, operation: str, payload: dict | None = None) -> Future:
        if not self.enabled:
            raise NotSetUp("reports_disabled")
        if not self.provider_name:
            raise NotSetUp("provider_not_set")
        try:
            from report_forge import host as report_host
        except ImportError:
            raise NotSetUp("report_package_missing") from None
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, name="mile201-reports", daemon=True).start()
        return asyncio.run_coroutine_threadsafe(self._dispatch(report_host, operation, payload), self._loop)

    async def _dispatch(self, report_host: Any, operation: str, payload: dict | None) -> dict:
        host = self._host
        if host is None:
            # No await up to the assignment: every request shares this one instance and its run state.
            self._host = host = report_host.create_report_provider_host(
                host_dependencies=report_host.load_report_host_dependencies(self.provider_name),
                provider_name=self.provider_name,
            )
            reason = (await host.dispatch("capabilities")).get("reason_code")
            if reason in _NOT_SET_UP:
                self._host = None
                raise NotSetUp(reason)
        try:
            return await host.dispatch(operation, payload)
        except report_host.ReportProviderRpcError as exc:
            raise HTTPException(exc.status_code, exc.reason_code) from None

    async def wait(self, future: Future) -> dict | None:
        """The result, or None while the call is still running. It is never cancelled."""
        waiting = asyncio.wrap_future(future)
        waiting.add_done_callback(lambda done: done.cancelled() or done.exception())
        done, _ = await asyncio.wait({waiting}, timeout=self.timeout)
        return waiting.result() if done else None

    def running(self, run_id: str) -> bool:
        future = self.finishing.get(run_id)
        return future is not None and not future.done()

    def start_finish(self, payload: dict) -> Future:
        run_id = payload.get("run_id")
        if not isinstance(run_id, str):
            return self.submit("finish", payload)  # The host rejects it.
        with self._lock:
            future = self.finishing.get(run_id)
        if future is None or (future.done() and _may_try_again(future)):
            future = self.submit("finish", payload)
            with self._lock:
                self.finishing[run_id] = future
        return future


def _may_try_again(future: Future) -> bool:
    """Only a finish that provably changed nothing, such as a refused confirmation."""
    if future.exception() is not None:
        return True
    result = future.result()
    return result.get("effect") == "none" and result.get("status") != "draft"


def _running(run_id: str, **fields: Any) -> dict:
    from report_forge.host import SCHEMA  # A run only exists when the package is there.

    return {"schema": SCHEMA, "run_id": run_id, "status": "running", "review_required": True, **fields}


def _not_set_up(reason: str, status_code: int = 409) -> JSONResponse:
    return JSONResponse(
        {"available": False, "status": "not_configured", "reason_code": reason},
        status_code=status_code,
    )


def build_report_router(runs: ReportRuns | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/reports")
    runs = runs or ReportRuns()

    def access(request: Request) -> None:
        if request_device_id(request) is None:
            raise HTTPException(403, "device_required")

    async def answer(operation: str, payload: dict | None = None) -> Any:
        try:
            result = await runs.wait(runs.submit(operation, payload))
        except NotSetUp as exc:
            return _not_set_up(str(exc))
        if result is None:
            raise HTTPException(504, "report_timeout")
        return result

    @router.get("/capabilities")
    async def capabilities(request: Request) -> Any:
        access(request)
        try:
            result = await runs.wait(runs.submit("capabilities"))
        except NotSetUp as exc:
            return _not_set_up(str(exc), 200)
        if result is None:
            raise HTTPException(504, "report_timeout")
        modes = [mode for mode in result["modes"] if mode == "local"]
        closed = {"available": False, "reason_code": "route_policy_mismatch"}
        return {
            **result, "modes": modes, "available": bool(result["available"] and modes), "watcher_available": False,
            "mode_statuses": {**result["mode_statuses"], "cloud": closed, "hybrid": closed},
        }

    @router.get("/sources")
    async def sources(request: Request, subject_ref: str = Query(max_length=191)) -> Any:
        access(request)
        return await answer("sources", {"subject_ref": subject_ref})

    @router.get("/status")
    async def report_status(request: Request, run_id: str = Query(max_length=191)) -> Any:
        access(request)
        if runs.running(run_id):
            return _running(run_id)
        return await answer("status", {"run_id": run_id})

    @router.post("/prepare")
    async def prepare(request: Request, payload: dict = Body()) -> Any:
        access(request)
        if payload.get("mode") != "local":
            raise HTTPException(403, "report_local_mode_only")
        return await answer("prepare", payload)

    @router.post("/finish")
    async def finish(request: Request, payload: dict = Body()) -> Any:
        access(request)
        try:
            result = await runs.wait(runs.start_finish(payload))
        except NotSetUp as exc:
            return _not_set_up(str(exc))
        if result is None:
            # Not a failure: the report can still be written. The state comes from /status.
            return JSONResponse(_running(
                payload["run_id"], effect="unknown", reason_code="finish_still_running", artifact_refs=[],
            ), status_code=202)
        return result

    @router.post("/cleanup")
    async def cleanup(request: Request, payload: dict = Body()) -> Any:
        access(request)
        run_id = payload.get("run_id")
        if isinstance(run_id, str) and runs.running(run_id):
            raise HTTPException(409, "report_finish_running")
        result = await answer("cleanup", payload)
        if isinstance(result, dict) and result.get("status") == "cleaned":
            runs.finishing.pop(run_id, None)
        return result

    return router
