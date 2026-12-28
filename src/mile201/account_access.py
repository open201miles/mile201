"""An explicit, paired, one-time read of a configured account's status."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from threading import Lock

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from mile201.device_auth import authenticate_device, request_device_id

PATH = "/api/connections/read-status"
KINDS = {"mail": "imap", "calendar": "caldav"}


@dataclass(frozen=True)
class _Profile:
    service: str
    device: str
    endpoint: str = field(repr=False)
    login: str = field(repr=False)

    @property
    def binding(self) -> str:
        value = json.dumps([self.service, self.device, self.endpoint, self.login], separators=(",", ":"))
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    @property
    def key(self) -> str:
        return f"org.open201miles.mile201.{self.service}.{self.binding}"


def _profile(service: str) -> _Profile | None:
    if service not in KINDS:
        return None
    prefix = "MILE201_" + service.upper()
    device = os.environ.get(prefix + "_DEVICE_ID", "")
    endpoint = os.environ.get(prefix + "_ENDPOINT", "")
    login = os.environ.get(prefix + "_LOGIN", "")
    if ((service == "mail" and not re.fullmatch(r"[A-Za-z0-9_@.+-]+", login))
            or (service == "calendar" and ":" in login)):
        return None
    if (re.fullmatch("[0-9a-f]{32}", device) and re.fullmatch(r"[!-~]{1,2048}", endpoint)
            and re.fullmatch(r"[!-~]{1,512}", login)):
        return _Profile(service, device, endpoint, login)
    return None


def _keyring():
    """Only native backends. Never fall back to a file, an environment password or a generic password prompt."""
    providers = {
        "darwin": ("keyring.backends.macOS", "Keyring"),
        "win32": ("keyring.backends.Windows", "WinVaultKeyring"),
        "linux": ("keyring.backends.SecretService", "Keyring"),
    }
    try:
        module, name = providers[sys.platform]
        return getattr(importlib.import_module(module), name)
    except Exception:
        return None


def _provider(registry):
    try:
        connector = registry.get_loaded_module("connectors")
        if getattr(connector, "__name__", None) == "connectors":
            module = importlib.import_module("connectors.account_check")
            if callable(module.check_account) and callable(module.configured):
                return module, connector.ConnectorConfig
    except (ImportError, OSError, AttributeError):
        pass
    return None


class _Secrets:
    def __init__(self, profile, backend, confirm):
        self.profile, self.backend, self.confirm = profile, backend, confirm

    def get_secret(self, key: str) -> str:
        if key == "username":
            self.confirm()
            return self.profile.login
        if key == "password":
            backend = self.backend()
            self.confirm()
            value = backend.get_password(self.profile.key, self.profile.login)
            self.confirm()  # A system dialog may have been open for some time.
            return value if isinstance(value, str) else ""
        return ""


def _unique(items):
    mapping = dict(items)
    if len(mapping) != len(items):
        raise ValueError("Duplicate field")
    return mapping


async def _choice(request: Request) -> dict:
    try:
        if request.query_params or request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise ValueError
        raw = bytearray()
        async for part in request.stream():
            if len(part) + len(raw) > 2048:
                raise ValueError
            raw.extend(part)
        choice = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if (not isinstance(choice, dict) or set(choice) != {"service", "binding", "confirm"}
                or choice["confirm"] is not True or choice["service"] not in KINDS
                or not re.fullmatch(r"[a-f0-9]{64}", choice["binding"])):
            raise ValueError
        return choice
    except (ValueError, KeyError, TypeError, RecursionError):
        raise HTTPException(400, "choose_confirmed_account") from None


def _result(service: str, report) -> dict:
    if not isinstance(report, dict) or report.get("status") != "verified" or report.get("service") != service:
        raise ValueError
    safe = {"scope": "remote_status", "service": service, "account_verified": True}
    if service == "mail":
        total, unseen = report["messages"], report["unseen"]
        if (set(report) != {"status", "service", "messages", "unseen"} or type(total) is not int
                or type(unseen) is not int or not 0 <= unseen <= total <= 4294967295):
            raise ValueError
        safe.update(messages=total, unseen=unseen)
    elif set(report) != {"status", "service"}:
        raise ValueError
    return safe


class AccountAccess:
    def __init__(self, modules, registry):
        self.modules = modules
        self.registry = registry
        self._busy = Lock()

    def _enabled(self):
        return any(row["id"] == "connectors" and row["enabled"] and row["status"] == "available"
                   for row in self.modules())

    def _confirm(self, request, profile):
        # No provider or keyring code may run between this check and the handoff.
        enabled = self._enabled()
        device = authenticate_device(request.app.state.db, request)["id"]
        if device != profile.device or not enabled or _profile(profile.service) != profile:
            raise HTTPException(409, "account_choice_changed")

    def _available(self, device: str | None, service: str):
        profile = _profile(service)
        if not profile or device != profile.device:
            return None
        if not self._enabled():
            return None
        try:
            api = _provider(self.registry)
            if not api:
                return None
            provider, config_type = api
            config = config_type(name=service, connector_type=KINDS[service], endpoint=profile.endpoint,
                                 auth_type="password_ref",
                                 auth_config={"_secret_refs": {"username": "username", "password": "password"}})
            if provider.configured(config) is not True:
                return None
            backend = _keyring()
            if backend is not None:
                return profile, provider, config, backend
        except Exception:
            pass
        return None

    def binding(self, device, service: str) -> str | None:
        source = self._available(device, service)
        return source[0].binding if source else None

    def capabilities(self, device) -> list:
        if not any(self.binding(device, kind) for kind in KINDS):
            return []
        return [{"method": "POST", "path": PATH, "kind": "action", "available": True, "auth": "device-bearer"}]

    def _read(self, request: Request, choice: dict) -> dict:
        if not self._busy.acquire(blocking=False):
            raise HTTPException(409, "account_check_running")
        try:
            device = authenticate_device(request.app.state.db, request)["id"]
            service = choice["service"]
            source = self._available(device, service)
            if source is None:
                raise HTTPException(404, "account_check_unavailable")
            profile, provider, config, backend = source
            if choice["binding"] != profile.binding:
                raise HTTPException(409, "account_choice_changed")

            def confirm():
                self._confirm(request, profile)

            confirm()
            try:
                reply = provider.check_account(config, secret_adapter=_Secrets(profile, backend, confirm))
                verified = _result(service, reply)
            except Exception:
                verified = None
            binding = self.binding(device, service)
            confirm()
            if binding != profile.binding:
                raise HTTPException(409, "account_choice_changed")
            if verified is None:
                raise HTTPException(503, "account_status_unavailable")
            return verified
        finally:
            self._busy.release()

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.post(PATH)
        async def read_status(request: Request) -> dict:
            if not request_device_id(request):
                raise HTTPException(403, "device_required")
            choice = await _choice(request)
            return await run_in_threadpool(self._read, request, choice)

        return router


if __name__ == "__main__":
    # Print only the operator's keyring namespace, never the login, endpoint or stored value.
    selected = _profile(sys.argv[1]) if len(sys.argv) == 2 else None
    if not selected:
        raise SystemExit("Supply mail or calendar and configure its device, login and endpoint.")
    print(selected.key)
