"""Device-authenticated local task reservations. Observations never include lease IDs."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from mile201 import task_leases as leases
from mile201.db import Mile201DB
from mile201.device_auth import request_device_id

PROTOCOL = "mile201.task-lease.v1"


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ttl_seconds: int = Field(default=1800, ge=60, le=86400)
    expected_version: int | None = Field(default=None, ge=1, le=leases.MAX_NUMBER)
    expected_fence: int | None = Field(default=None, ge=0, le=leases.MAX_NUMBER)


class LeaseProof(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    lease_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    fence: int = Field(ge=1, le=leases.MAX_NUMBER)

    def pair(self) -> tuple[str, int]:
        return self.lease_id, self.fence


def local_device(request: Request) -> str | None:
    server = request.scope.get("server")
    if (not request.client or request.client.host != "127.0.0.1"
            or not server or server[0] != "127.0.0.1" or request.url.hostname != "127.0.0.1"):
        return None
    return request_device_id(request)


def capabilities() -> list[dict]:
    return [
        {"method": "POST", "path": "/api/tasks/{id}/lease" + suffix, "available": True,
         "auth": "device-bearer", "kind": "write", "protocol": PROTOCOL}
        for suffix in ("", "/renew", "/release")
    ]


def ticket_list(store: Mile201DB, request: Request, after: str | None) -> dict:
    if after is None:
        return {}
    device = local_device(request)
    if not device:
        raise HTTPException(403, "task_lease_ipv4_device_required")
    if after and not leases.TICKET.fullmatch(after):
        raise HTTPException(422, "task_lease_cursor_invalid")
    with store._connect() as conn:
        return {"ticket_leases": leases.ticket_page(conn, device, after)}


def build_lease_router(store: Mile201DB) -> APIRouter:
    router = APIRouter()

    def change(request: Request, key: str, *, claim: Claim | None = None,
               proof: LeaseProof | None = None, release: bool = False) -> dict:
        device = local_device(request)
        if not device:
            raise HTTPException(403, "task_lease_ipv4_device_required")
        ticket = leases.TICKET.fullmatch(key) is not None
        if not ticket and not (key.isascii() and key.isdecimal() and len(key) <= 16
                               and key[0] != "0" and int(key) <= leases.MAX_NUMBER):
            raise HTTPException(422, "task_lease_resource_invalid")
        if claim and ((claim.expected_version is None) != ticket or (claim.expected_fence is None) != ticket):
            raise HTTPException(422, "task_lease_expectations_invalid")
        try:
            with store._connect() as conn:
                return leases.change(
                    conn, key, device, release=release,
                    proof=proof.pair() if proof else None,
                    claim=(claim.ttl_seconds, claim.expected_version, claim.expected_fence) if claim else None,
                )
        except LookupError as exc:
            raise HTTPException(404, "task_not_found") from exc
        except leases.LeaseConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(503, "task_lease_unavailable") from exc

    @router.post("/api/tasks/{task_id}/lease")
    def take(task_id: str, body: Claim, request: Request) -> dict:
        return change(request, task_id, claim=body)

    @router.post("/api/tasks/{task_id}/lease/renew")
    def renew(task_id: str, body: LeaseProof, request: Request) -> dict:
        return change(request, task_id, proof=body)

    @router.post("/api/tasks/{task_id}/lease/release")
    def release(task_id: str, body: LeaseProof, request: Request) -> dict:
        return change(request, task_id, proof=body, release=True)

    return router
