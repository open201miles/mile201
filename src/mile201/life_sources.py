"""Paired, read-only Life views. File names belong to this workspace and never come from the client."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import stat
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

from mile201.adapters import AdapterRegistry
from mile201.device_auth import request_device_id

HEALTH = "/api/life/overview"
AGENDA = "/api/agenda"
EXPORT = AGENDA + "/export"
_MEDIA = {"html": "text/html", "md": "text/markdown", "txt": "text/plain", "pdf": "application/pdf"}
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_SLOT = BoundedSemaphore(2)


def _grant(kind: str) -> tuple[str, str] | None:
    device = os.environ.get(f"MILE201_{kind}_DEVICE_ID", "")
    digest = os.environ.get(f"MILE201_{kind}_SNAPSHOT_SHA256", "")
    if re.fullmatch("[0-9a-f]{32}", device) and re.fullmatch("[0-9A-Fa-f]{64}", digest):
        return device, digest.lower()
    return None


def _provider(registry: AdapterRegistry, name: str):
    try:
        module = registry.get_loaded_module("assistant-core")
        if getattr(module, "__name__", None) == "assistant_core":
            view = importlib.import_module("assistant_core." + name)
            if callable(getattr(view, 'agenda_overview' if name == 'agenda' else name, None)):
                return view
    except (ImportError, OSError, AttributeError):
        pass
    return None


def _local(path: Path) -> bool:
    if (not path.is_absolute() or ".." in path.parts or str(path).startswith(("//", "\\\\"))
            or ":" in str(path)[len(path.drive):]):
        return False
    markers = ("onedrive", "dropbox", "icloud", "googledrive", "mobiledocuments", "cloudstorage")
    for folder in path.parents:
        if any(m in re.sub(r"[\s_-]+", "", folder.name.casefold()) for m in markers):
            return False
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or _link(info):
            return False
    return True


def _link(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _identity(info: os.stat_result):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _stamp(info: os.stat_result):
    return (*_identity(info), info.st_ctime_ns)


def _checked(path: Path, digest: str, limit: int, *, keep=False):
    if not _local(path):
        raise ValueError
    start = path.lstat()
    if not stat.S_ISREG(start.st_mode) or _link(start) or start.st_nlink != 1 or not 1 <= start.st_size <= limit:
        raise ValueError
    with path.open("rb") as stream:
        # Windows can expose creation time on the path and change time on the handle.
        # Compare ctime across successive reads of the same view, never between views.
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or _identity(opened) != _identity(start):
            raise ValueError
        sha = hashlib.sha256()
        content = bytearray()
        remaining = start.st_size
        while remaining:
            block = stream.read(min(remaining, 65536))
            if not block:
                raise ValueError
            remaining -= len(block)
            sha.update(block)
            if keep:
                content.extend(block)
        if _stamp(os.fstat(stream.fileno())) != _stamp(opened) or sha.hexdigest() != digest:
            raise ValueError
    if _stamp(path.lstat()) != _stamp(start):
        raise ValueError
    return _stamp(start), content


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid(_):
    raise ValueError


def _health(path: Path, digest: str, provider) -> dict:
    try:
        if not _local(path):
            raise ValueError
        path.lstat()
    except FileNotFoundError:
        # A missing approved copy is not a measurement. Do not query another store.
        return {"data_source": "empty_configured", "local_only": True, "zero_pii": True,
                "reason_code": "health_store_not_created_yet"}
    before, _ = _checked(path, digest, 64 << 20)
    data = provider.health_summary(path)
    if before != _stamp(path.lstat()) or not _local(path) or not isinstance(data, dict):
        raise ValueError
    if data.get("local_only") is not True or data.get("zero_pii") is not True or data.get("data_source") != "measured":
        raise ValueError
    out = {"local_only": True, "zero_pii": True, "data_source": "measured"}
    for key in ("spoon_budget", "upcoming_exams_30d", "active_entries_count"):
        value = data.get(key)
        if value is not None and (type(value) is not int or not 0 <= value < 2**53
                                  or (key == "spoon_budget" and not 1 <= value <= 10)):
            raise ValueError
        out[key] = value
    updated = data.get("last_recorded_at")
    if updated is not None:
        from datetime import date
        if not isinstance(updated, str) or date.fromisoformat(updated).isoformat() != updated:
            raise ValueError
    out["last_recorded_at"] = updated
    return out


class LifeViews:
    def __init__(self, state: Path, registry: AdapterRegistry):
        self.state = state
        self.grants = {}
        self.providers = {}
        health = _grant("HEALTH")
        agenda = _grant("AGENDA")
        if health:
            self.grants[HEALTH] = health
            self.providers[HEALTH] = _provider(registry, "health_summary")
        if agenda:
            self.grants[AGENDA] = self.grants[EXPORT] = agenda
            available = _provider(registry, "agenda")
            self.providers[AGENDA] = available
            self.providers[EXPORT] = _provider(registry, "agenda_report") if available else None

    def capabilities(self, device: str | None) -> list:
        return [{"method": "GET", "path": path, "kind": "read", "auth": "device-bearer",
                 "available": self.providers[path] is not None,
                 "reason_code": "life_provider_unavailable" if self.providers[path] is None else None}
                for path, (owner, _) in self.grants.items() if device == owner]

    def router(self) -> APIRouter:
        # Keep the optional endpoints out of global discovery. The paired client uses capabilities.
        router = APIRouter(include_in_schema=False)
        if HEALTH in self.grants:
            @router.get(HEALTH)
            def health(request: Request, response: Response) -> dict:
                response.headers.update(_HEADERS)
                return self._read(HEALTH, request)
        if AGENDA in self.grants:
            @router.get(AGENDA)
            def agenda(request: Request, response: Response) -> dict:
                response.headers.update(_HEADERS)
                return self._read(AGENDA, request)

            @router.get(EXPORT)
            def export(request: Request) -> Response:
                return self._read(EXPORT, request)
        return router

    def _read(self, path: str, request: Request) -> Any:
        owner, digest = self.grants[path]
        if request_device_id(request) != owner:
            raise HTTPException(404, "not_available")
        provider = self.providers[path]
        if provider is None:
            raise HTTPException(503, "life_provider_unavailable")
        query = request.query_params
        keys = {"horizon", "format", "language"} if path == EXPORT else {"horizon"} if path == AGENDA else set()
        horizon = query.get("horizon", "all")
        fmt = query.get("format", "pdf")
        lang = query.get("language", "de")
        if (set(query) - keys or len(query.multi_items()) != len(query)
                or horizon not in ("all", "short", "mid", "long") or fmt not in _MEDIA or lang not in ("de", "en")):
            raise HTTPException(400, "invalid_life_request")
        if not _SLOT.acquire(blocking=False):
            raise HTTPException(503, "life_source_busy")
        try:
            if path == HEALTH:
                return {"health_energy": _health(self.state / "health-snapshot.db", digest, provider)}
            _, raw = _checked(self.state / "agenda-snapshot.json", digest, 2 << 20, keep=True)
            data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_invalid)
            if path == AGENDA:
                return provider.agenda_overview(data, horizon)
            try:
                content = provider.agenda_report(data, fmt, horizon, language=lang)
            except provider.PdfTextUnavailable:
                raise HTTPException(422, "use_unicode_export") from None
            name = f"mile201-agenda-{horizon}.{fmt}"
            return Response(content, media_type=_MEDIA[fmt], headers={
                **_HEADERS, "Content-Disposition": f'attachment; filename="{name}"',
            })
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            raise HTTPException(503, "life_source_unavailable") from None
        finally:
            _SLOT.release()
