"""Read-only view of the rules, decisions and locks of this computer."""

from __future__ import annotations

import hashlib
import importlib
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query

from mile201.adapters import AdapterRegistry

log = logging.getLogger(__name__)

MODULE_ID = "policy-registry"
MAX_BYTES = 16 * 1024 * 1024
Kind = Literal["policy", "rule", "decision", "evidence", "decision-candidate"]
# Everything else stays here: paths, sessions, quotes, summaries and owners.
FIELDS = ("id", "kind", "title", "scope", "version", "privacy", "status", "adoption", "priority", "precedence",
          "valid_from", "valid_until", "supersedes", "superseded_by", "consumers")


LOCK_MODULE_ID = "lock-master"
LOCK_ROOTS_ENV = "MILE201_LOCK_ROOTS"
LOCK_CACHE_SECONDS = 30


class RulesUnavailable(RuntimeError):
    """A bounded reason safe to expose to an authenticated client."""


class Rules:
    def __init__(self, adapters: AdapterRegistry) -> None:
        self.module = adapters.get_loaded_module(MODULE_ID)

    def _registry(self) -> tuple[Any, Path]:
        if self.module is None:
            raise RulesUnavailable("policy_provider_not_configured")
        try:
            registry = self.module.PolicyRegistry()
            path = Path(registry.path)
            if not path.is_file():  # The library would report an empty registry.
                raise RulesUnavailable("policy_registry_missing")
            if path.stat().st_size > MAX_BYTES:
                raise RulesUnavailable("policy_registry_too_large")
        except RulesUnavailable:
            raise
        except Exception as exc:
            log.warning("Policy registry unavailable: %s", type(exc).__name__)
            raise RulesUnavailable("policy_provider_unavailable") from exc
        return registry, path

    @property
    def reason_code(self) -> str | None:
        """Why there are no rules to show now. The file can appear while the host runs."""
        try:
            self._registry()
        except RulesUnavailable as exc:
            return str(exc)
        return None

    def read(self, *, scope: str | None = None, consumer: str | None = None, query: str = "",
             kind: str | None = None, effective: bool = False) -> dict[str, Any]:
        registry, path = self._registry()
        try:
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            entries = [_entry(item) for item in registry.search(query, scope=scope, consumer=consumer, kind=kind)]
            resolved = registry.resolve(scope=scope, consumer=consumer, query=query) if effective else None
            changed = hashlib.sha256(path.read_bytes()).hexdigest() != before
            result = {
                "schema": "mile201.policy-registry.v1", "availability": "available", "source": MODULE_ID,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "provider": {"id": MODULE_ID, "version": getattr(self.module, "__version__", None)},
                "registry_version": before, "read_only": True, "enforcement_verified": False,
                "entries": entries, "count": len(entries), "source_verification_complete": False,
                "decision_writer": {"id": "decision-clicker", "available": False,
                                    "reason": "decision_writer_not_connected"},
            }
            if resolved is not None:
                selected = resolved["selected"]
                result["effective"] = {
                    **{key: resolved[key] for key in ("status", "reason", "interaction_mode", "interaction_source",
                                                      "governance_binding", "external_effect_gates")},
                    "selected": _entry(selected) if selected else None,
                    "candidate_ids": [item["id"] for item in resolved["candidates"]],
                }
        except Exception as exc:  # The library's messages contain paths.
            log.warning("Policy registry could not be read: %s", type(exc).__name__)
            raise RulesUnavailable("policy_registry_read_failed") from exc
        if changed:
            raise HTTPException(409, "policy_registry_changed_during_read")
        return result


def _entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        **{key: entry[key] for key in FIELDS if key in entry},
        "source": {"type": "remote-pointer" if "://" in str(entry["source"]["uri"]) else "local-pointer",
                   "label": entry["id"]},
        "source_sha256": (entry.get("hash") or {}).get("value") or None,
        # ponytail: sources are not hashed here, a file in a cloud folder can block the request for minutes.
        # Add a separate check with a time limit when the page needs it.
        "source_state": "unchecked", "source_verified": False, "enforcement_verified": False,
    }


class Locks:
    """Active locks in the folders this computer names. Without named folders the state is unknown, not zero."""

    def __init__(self, adapters: AdapterRegistry) -> None:
        self.adapters = adapters
        self.path = Path(os.environ.get(LOCK_ROOTS_ENV) or Path.home() / ".lock-master" / "lock_roots.json")
        self._busy = threading.Lock()
        self._last: tuple[float, dict[str, Any]] | None = None

    def _scanner(self) -> Any:
        # The adapter names the first module of the package. The scan has its own, which a broken package lacks.
        if self.adapters.get_loaded_module(LOCK_MODULE_ID) is None:
            raise RulesUnavailable("lock_module_not_configured")
        try:
            return importlib.import_module("lock_scan")
        except Exception as exc:
            log.warning("Lock scan unavailable: %s", type(exc).__name__)
            raise RulesUnavailable("lock_module_unavailable") from exc

    def _ready(self) -> Any:
        scanner = self._scanner()
        if not self.path.is_file():  # The library would fall back to its example folders.
            raise RulesUnavailable("lock_folders_not_configured")
        return scanner

    @property
    def reason_code(self) -> str | None:
        """Why there are no locks to show now. The file can appear while the host runs."""
        try:
            self._ready()
        except RulesUnavailable as exc:
            return str(exc)
        return None

    def read(self) -> dict[str, Any]:
        with self._busy:  # A scan of a cloud folder is slow. Several open pages share one.
            if self._last is None or time.monotonic() - self._last[0] > LOCK_CACHE_SECONDS:
                answer = self._scan()
                self._last = (time.monotonic(), answer)
            return {**self._last[1], "checked_at": datetime.now(timezone.utc).isoformat()}

    def _scan(self) -> dict[str, Any]:
        result = {"schema": "mile201.locks.v1", "availability": "unavailable", "source": LOCK_MODULE_ID,
                  "scanned_at": None, "count": None, "error": None, "locks": []}
        try:
            scanner = self._ready()
            config = scanner.load_config(self.path)
            folders = [Path(root["path"]) for root in config.get("roots", [])]
            missing = sum(not folder.is_dir() for folder in folders)  # The library skips them without a word.
            if missing == len(folders):
                return {**result, "error": "lock_folders_missing" if folders else "lock_folders_not_configured"}
            found = [_lock(scanner, item) for item in scanner.collect_locks(config)]
        except RulesUnavailable as exc:
            return {**result, "error": str(exc)}
        except Exception as exc:  # The library's messages contain paths.
            log.warning("Lock scan failed: %s", type(exc).__name__)
            return {**result, "error": "lock_scan_failed"}
        return {**result, "scanned_at": datetime.now(timezone.utc).isoformat(), "locks": found, "count": len(found),
                "availability": "partial" if missing else "available",
                "error": "lock_folder_missing" if missing else None}


def _lock(scanner: Any, item: dict[str, Any]) -> dict[str, Any]:
    """Name, area, kind and state. Path, owner and purpose stay here."""
    path, tools = Path(item["path"]), scanner.lock_utils
    kind = next((name for name, test in (("user", tools.is_user_lock), ("condition", tools.is_condition_lock),
                                         ("until", tools.is_until_lock)) if test(path)), "project")
    return {"name": path.name, "scope": item.get("scope") or None, "type": kind, "status": "active"}


def build_governance_router(rules: Rules, locks: Locks) -> APIRouter:
    router = APIRouter(prefix="/api/governance")

    def read(**options) -> dict[str, Any]:
        try:
            return rules.read(**options)
        except RulesUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc

    @router.get("/policy-registry")
    def registry_entries(
        scope: str | None = Query(default=None, max_length=256),
        consumer: str | None = Query(default=None, max_length=256),
        query: str = Query(default="", max_length=512),
        kind: Kind | None = None,
    ) -> dict[str, Any]:
        return read(scope=scope, consumer=consumer, query=query, kind=kind)

    @router.get("/effective-policy")
    def effective_policy(
        scope: str = Query(min_length=1, max_length=256),
        consumer: str | None = Query(default=None, max_length=256),
        query: str = Query(default="", max_length=512),
    ) -> dict[str, Any]:
        return read(scope=scope, consumer=consumer, query=query, effective=True)

    @router.get("/decisions")
    def decisions() -> dict[str, Any]:
        result = read(kind="decision")
        return {**result, "decisions": result["entries"]}

    @router.get("/policies")
    def policies() -> dict[str, Any]:
        result = read()
        rows = [item for item in result["entries"] if item["kind"] in ("policy", "rule")]
        return {**result, "policies": rows, "count": len(rows)}

    @router.get("/locks")
    def active_locks() -> dict[str, Any]:
        return locks.read()

    @router.get("/status")
    def status() -> dict[str, Any]:
        """Overview: the locks and the rules of this computer. Each part says on its own whether it is available."""
        held = locks.read()
        try:
            entries, reason = rules.read()["entries"], None
        except RulesUnavailable as exc:
            entries, reason = [], str(exc)
        return {
            "status": "ok" if held["availability"] == "available" else "unknown",
            **{key: held[key] for key in ("availability", "source", "error", "scanned_at")},
            "timestamp": held["checked_at"], "active_locks": held["locks"], "lock_count": held["count"],
            "recent_decisions": [item for item in entries if item["kind"] == "decision"][:15],
            "policies": [item for item in entries if item["kind"] in ("policy", "rule")],
            "policies_availability": "unavailable" if reason else "available", "policies_reason": reason,
            "policy_source": MODULE_ID, "enforcement_verified": False,
        }

    return router
