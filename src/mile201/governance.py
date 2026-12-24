"""Read-only view of the rules and decisions in this computer's policy registry."""

from __future__ import annotations

import hashlib
import logging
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


def build_governance_router(rules: Rules) -> APIRouter:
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

    @router.get("/status")
    def status() -> dict[str, Any]:
        """Overview of the rules page. This host does not read locks yet, so their state stays unknown."""
        try:
            entries, reason = rules.read()["entries"], None
        except RulesUnavailable as exc:
            entries, reason = [], str(exc)
        return {
            "status": "unknown", "availability": "unavailable", "source": "lock-master", "error": "locks_not_connected",
            "timestamp": datetime.now(timezone.utc).isoformat(), "scanned_at": None, "active_locks": [], "lock_count": None,
            "recent_decisions": [item for item in entries if item["kind"] == "decision"][:15],
            "policies": [item for item in entries if item["kind"] in ("policy", "rule")],
            "policies_availability": "unavailable" if reason else "available", "policies_reason": reason,
            "policy_source": MODULE_ID, "enforcement_verified": False,
        }

    return router
