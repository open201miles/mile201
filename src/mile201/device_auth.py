"""Pair and authenticate local devices using short-lived codes and revocable tokens."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from mile201.db import Mile201DB

LOOPBACK_HOSTS = ("127.0.0.1", "::1")
ENROLL_PATH = "/api/device-auth/enroll"
PAIRING_TTL = 600
PAIRING_PATTERN = re.compile(r"m201p_[A-Za-z0-9_-]{43}")
TOKEN_PATTERN = re.compile(r"m201d_[A-Za-z0-9_-]{43}")


class DeviceAuthConfigError(ValueError):
    """The selected authentication mode cannot be served safely."""


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def create_pairing_code(db: Mile201DB) -> str:
    code = "m201p_" + secrets.token_urlsafe(32)
    now = int(time.time())
    db.create_device_pairing(_digest(code), now=now, expires_at=now + PAIRING_TTL)
    return code


def require_loopback(request: Request) -> None:
    authority = request.headers.get("host", "")
    try:
        host = urlsplit("//" + authority)
        valid = (
            host.hostname in (*LOOPBACK_HOSTS, "localhost")
            and host.username is None and not host.path and not host.query and not host.fragment
            and not any(char.isspace() for char in authority)
            and (host.port is None or host.port > 0)
        )
    except ValueError:
        valid = False
    if not valid or request.client is None or request.client.host not in LOOPBACK_HOSTS:
        raise HTTPException(403, "device_loopback_required")


def authenticate_device(db: Mile201DB, request: Request) -> dict[str, Any]:
    token = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not request.headers.get("Authorization", "").startswith("Bearer ") or not TOKEN_PATTERN.fullmatch(token):
        raise HTTPException(401, "device_credential_required")
    try:
        device = db.active_device(_digest(token))
    except (sqlite3.Error, OSError) as exc:
        raise HTTPException(503, "device_auth_unavailable") from exc
    if device is None:
        raise HTTPException(401, "device_credential_invalid")
    return device


async def _enrollment_body(request: Request) -> tuple[str, str]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "device_enrollment_requires_json")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4096:
            raise HTTPException(413, "device_enrollment_too_large")
        data.extend(chunk)
    try:
        document = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "device_enrollment_invalid") from exc
    if not isinstance(document, dict) or set(document) != {"code", "label"}:
        raise HTTPException(422, "device_enrollment_invalid")
    code, label = document["code"], document["label"]
    if not isinstance(code, str) or not PAIRING_PATTERN.fullmatch(code):
        raise HTTPException(422, "device_enrollment_invalid")
    if not isinstance(label, str) or not 1 <= len(label.strip()) <= 80 or not label.isprintable():
        raise HTTPException(422, "device_label_invalid")
    return code, label.strip()


def build_device_auth_router(db: Mile201DB) -> APIRouter:
    router = APIRouter()

    @router.post(ENROLL_PATH, status_code=201)
    async def enroll(request: Request) -> dict[str, str]:
        require_loopback(request)
        if request.headers.get("Origin") != f"{request.url.scheme}://{request.headers['host']}":
            raise HTTPException(403, "device_enrollment_origin_invalid")
        code, label = await _enrollment_body(request)
        device_id = uuid.uuid4().hex
        token = "m201d_" + secrets.token_urlsafe(32)
        try:
            enrolled = await run_in_threadpool(
                db.enroll_device, _digest(code), now=int(time.time()), device_id=device_id,
                label=label, digest=_digest(token),
            )
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(503, "device_auth_unavailable") from exc
        if not enrolled:
            raise HTTPException(403, "device_enrollment_code_invalid_or_expired")
        return {"id": device_id, "label": label, "token": token}

    @router.get("/api/device-auth/me")
    def current_device(request: Request) -> dict[str, Any]:
        return request.state.device

    @router.post("/api/device-auth/logout", status_code=204)
    def logout(request: Request) -> None:
        try:
            db.revoke_device(request.state.device["id"])
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(503, "device_auth_unavailable") from exc

    return router


def request_device_id(request: Request) -> str | None:
    device = getattr(request.state, "device", None)
    return device["id"] if device else None


def device_session_id(request: Request, session_id: str) -> str:
    normalized = session_id.strip()
    if normalized.startswith("device:"):
        raise HTTPException(404, "session_not_found")
    device_id = request_device_id(request)
    if device_id and not normalized:
        raise HTTPException(422, "session_id_required")
    return f"device:{device_id}:{normalized}" if device_id else session_id


def public_session_fields(record: dict[str, Any], request: Request) -> dict[str, Any]:
    device_id = request_device_id(request)
    if device_id:
        prefix = f"device:{device_id}:"
        for field in ("id", "session_id"):
            if isinstance(record.get(field), str):
                record[field] = record[field].removeprefix(prefix)
    return record
