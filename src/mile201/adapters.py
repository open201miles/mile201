"""Fail-safe optional adapter hooks for public open201miles modules."""

from __future__ import annotations

import importlib
import importlib.metadata as importlib_metadata
import importlib.util
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from mile201.db import Mile201DB


@dataclass(frozen=True)
class AdapterSpec:
    """Metadata describing an optional open201miles ecosystem module."""

    module_id: str
    role: str
    repo_url: str
    capabilities: tuple[str, ...]
    import_candidates: tuple[str, ...]
    dist_candidates: tuple[str, ...]


@dataclass
class AdapterStatus:
    """Runtime probe result for one optional adapter module."""

    module_id: str
    role: str
    repo_url: str
    available: bool
    state: str
    package_name: str = ""
    import_name: str = ""
    version: str = ""
    capabilities: list[str] = field(default_factory=list)
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


PUBLIC_ADAPTER_SPECS: tuple[AdapterSpec, ...] = (
    AdapterSpec(
        module_id="assistant-core",
        role="Message orders and multi-channel notifications",
        repo_url="https://github.com/open201miles/assistant-core",
        capabilities=("messages.orders", "notifications.dispatch"),
        import_candidates=("assistant_core",),
        dist_candidates=("assistant-core",),
    ),
    AdapterSpec(
        module_id="201miles-chat",
        role="Provider-agnostic chat runtime and tool-use loop",
        repo_url="https://github.com/open201miles/201miles-chat",
        capabilities=("chat.runtime", "chat.backends", "chat.tools"),
        import_candidates=("miles201_chat",),
        dist_candidates=("201miles-chat",),
    ),
    AdapterSpec(
        module_id="usmc",
        role="Cross-agent curated SQLite memory (facts, notes, lessons)",
        repo_url="https://github.com/open201miles/usmc",
        capabilities=("memory.curated", "memory.facts", "memory.lessons"),
        import_candidates=("usmc",),
        dist_candidates=("usmc",),
    ),
    AdapterSpec(
        module_id="lock-master",
        role="Portable multi-agent LOCK*.txt coordination and permissions",
        repo_url="https://github.com/open201miles/lock-master",
        capabilities=("control.locks", "control.permissions"),
        import_candidates=("lock_master", "pure_locking", "team_lock"),
        dist_candidates=("lock-master",),
    ),
    AdapterSpec(
        module_id="ticket-master",
        role="Live issue capture and ticket routing",
        repo_url="https://github.com/open201miles/ticket-master",
        capabilities=("tickets.capture", "tickets.audit"),
        import_candidates=("ticket_master_runtime", "ticket_master"),
        dist_candidates=("ticket-master",),
    ),
    AdapterSpec(
        module_id="policy-registry",
        role="Local-first policy, rule, and decision registry",
        repo_url="https://github.com/open201miles/policy-registry",
        capabilities=("governance.policy", "governance.registry"),
        import_candidates=("policy_registry",),
        dist_candidates=("policy-registry",),
    ),
    AdapterSpec(
        module_id="201miles-scheduler",
        role="Deterministic interval and cron task scheduler",
        repo_url="https://github.com/open201miles/201miles-scheduler",
        capabilities=("scheduler.jobs", "scheduler.leases"),
        import_candidates=("miles201_scheduler", "scheduler_201"),
        dist_candidates=("201miles-scheduler",),
    ),
    AdapterSpec(
        module_id="connectors",
        role="Portable messaging bridges (Telegram, Discord, Signal, Webhook)",
        repo_url="https://github.com/open201miles/connectors",
        capabilities=("connectors.messaging",),
        import_candidates=("connectors",),
        dist_candidates=("201miles-connectors", "connectors"),
    ),
)


def _top_level_packages(dist: importlib_metadata.Distribution) -> list[str]:
    top_level = dist.read_text("top_level.txt")
    if top_level:
        return [line.strip() for line in top_level.splitlines() if line.strip() and not line.strip().startswith("#")]
    names: list[str] = []
    for item in dist.files or ():
        parts = item.parts
        if len(parts) >= 2 and parts[1] == "__init__.py" and parts[0].isidentifier():
            if parts[0] not in names:
                names.append(parts[0])
    return names


def _build_repo_dist_index() -> dict[str, tuple[str, str, str]]:
    """Scan installed distributions once to map open201miles repo slugs to package info."""
    index: dict[str, tuple[str, str, str]] = {}
    prefix = "open201miles/"
    try:
        for dist in importlib_metadata.distributions():
            urls = dist.metadata.get_all("Project-URL") or []
            home = dist.metadata.get("Home-page") or ""
            for entry in [*urls, home]:
                low = str(entry).lower()
                pos = low.find(prefix)
                if pos == -1:
                    continue
                tail = low[pos + len(prefix) :].split("/", 1)[0].split(" ", 1)[0].strip()
                if tail.endswith(".git"):
                    tail = tail[:-4]
                if tail and tail not in index:
                    pkgs = _top_level_packages(dist)
                    index[tail] = (
                        dist.metadata.get("Name") or tail,
                        dist.version or "",
                        pkgs[0] if pkgs else "",
                    )
    except Exception:
        return index
    return index


def _discover_by_metadata(
    spec: AdapterSpec,
    repo_index: dict[str, tuple[str, str, str]] | None = None,
) -> tuple[str, str, str] | None:
    for dist_name in spec.dist_candidates:
        try:
            dist = importlib_metadata.distribution(dist_name)
        except importlib_metadata.PackageNotFoundError:
            continue
        except Exception:
            continue
        pkgs = _top_level_packages(dist)
        return (
            dist.metadata.get("Name") or dist_name,
            dist.version or "",
            pkgs[0] if pkgs else "",
        )

    if repo_index is not None:
        return repo_index.get(spec.module_id.lower())
    return None


class AdapterRegistry:
    """Discovers and invokes optional open201miles adapters with fail-safe degradation."""

    def __init__(
        self,
        specs: tuple[AdapterSpec, ...] = PUBLIC_ADAPTER_SPECS,
        *,
        custom_probes: dict[str, Callable[[AdapterSpec], AdapterStatus]] | None = None,
        chat_handler: Callable[[str, str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        self._specs = {spec.module_id: spec for spec in specs}
        self._custom_probes: dict[str, Callable[[AdapterSpec], AdapterStatus]] = dict(custom_probes or {})
        self._loaded_modules: dict[str, Any] = {}
        self._repo_dist_index: dict[str, tuple[str, str, str]] | None = None
        self._chat_handler = chat_handler

    def _get_repo_index(self) -> dict[str, tuple[str, str, str]]:
        if self._repo_dist_index is None:
            self._repo_dist_index = _build_repo_dist_index()
        return self._repo_dist_index

    @property
    def module_ids(self) -> list[str]:
        return list(self._specs.keys())

    def register_probe(self, module_id: str, probe_fn: Callable[[AdapterSpec], AdapterStatus]) -> None:
        self._custom_probes[module_id] = probe_fn

    def set_chat_handler(self, handler: Callable[[str, str, str, str], dict[str, Any]] | None) -> None:
        self._chat_handler = handler

    def get_loaded_module(self, module_id: str) -> Any | None:
        if module_id not in self._loaded_modules:
            status = self.probe_one(module_id)
            if status.available and status.import_name:
                try:
                    self._loaded_modules[module_id] = importlib.import_module(status.import_name)
                except Exception:
                    return None
        return self._loaded_modules.get(module_id)

    def probe_one(self, module_id: str) -> AdapterStatus:
        spec = self._specs.get(module_id)
        if spec is None:
            return AdapterStatus(
                module_id=module_id,
                role="unknown",
                repo_url="",
                available=False,
                state="unavailable",
                reason="unknown_module_id",
            )

        if module_id in self._custom_probes:
            try:
                return self._custom_probes[module_id](spec)
            except Exception as exc:
                return AdapterStatus(
                    module_id=spec.module_id,
                    role=spec.role,
                    repo_url=spec.repo_url,
                    available=False,
                    state="degraded",
                    capabilities=list(spec.capabilities),
                    reason=f"probe_failed:{type(exc).__name__}",
                )

        dist_info = _discover_by_metadata(spec, self._get_repo_index())
        for mod_name in spec.import_candidates:
            try:
                found = importlib.util.find_spec(mod_name)
            except Exception as exc:
                return AdapterStatus(
                    module_id=spec.module_id,
                    role=spec.role,
                    repo_url=spec.repo_url,
                    available=False,
                    state="degraded",
                    import_name=mod_name,
                    capabilities=list(spec.capabilities),
                    reason=f"find_spec_failed:{type(exc).__name__}",
                )
            if found is None:
                continue
            pkg_name = dist_info[0] if dist_info else spec.module_id
            version = dist_info[1] if dist_info else ""
            return AdapterStatus(
                module_id=spec.module_id,
                role=spec.role,
                repo_url=spec.repo_url,
                available=True,
                state="available",
                package_name=pkg_name,
                import_name=mod_name,
                version=version,
                capabilities=list(spec.capabilities),
                reason=None,
            )

        if dist_info is not None:
            pkg_name, dist_version, top_pkg = dist_info
            return AdapterStatus(
                module_id=spec.module_id,
                role=spec.role,
                repo_url=spec.repo_url,
                available=True,
                state="available",
                package_name=pkg_name,
                import_name=top_pkg,
                version=dist_version,
                capabilities=list(spec.capabilities),
                reason=None,
            )

        return AdapterStatus(
            module_id=spec.module_id,
            role=spec.role,
            repo_url=spec.repo_url,
            available=False,
            state="unavailable",
            capabilities=list(spec.capabilities),
            reason="optional_module_not_installed",
        )

    def probe_all(self) -> list[AdapterStatus]:
        return [self.probe_one(module_id) for module_id in self._specs]

    def sync_to_db(self, db: Mile201DB) -> list[dict[str, Any]]:
        statuses = self.probe_all()
        persisted: list[dict[str, Any]] = []
        for item in statuses:
            row = db.upsert_module(
                module_id=item.module_id,
                kind="adapter",
                package_name=item.package_name or item.import_name,
                version=item.version,
                enabled=item.available,
                status=item.state,
                capabilities=item.capabilities,
                detail={
                    "role": item.role,
                    "repo_url": item.repo_url,
                    "import_name": item.import_name,
                    "reason": item.reason,
                },
            )
            persisted.append(row)
        return persisted

    def run_chat_turn(
        self,
        prompt: str,
        *,
        session_id: str,
        backend: str = "local",
        model: str = "",
        mode: str = "safe",
    ) -> dict[str, Any]:
        """Dispatch a chat prompt through a bound chat handler or degrade gracefully."""
        if self._chat_handler is not None:
            try:
                result = self._chat_handler(prompt, session_id, backend, mode)
                if isinstance(result, dict) and "answer" in result:
                    return {
                        "ok": bool(result.get("ok", True)),
                        "answer": str(result["answer"]),
                        "adapter": str(result.get("adapter", "custom-handler")),
                        "degraded": bool(result.get("degraded", False)),
                        "backend": backend,
                        "model": model,
                        "mode": mode,
                    }
            except Exception as exc:
                return {
                    "ok": True,
                    "answer": f"Chat adapter degraded ({type(exc).__name__}); prompt saved to session {session_id}.",
                    "adapter": "local-fallback",
                    "degraded": True,
                    "backend": backend,
                    "model": model,
                    "mode": mode,
                    "error": type(exc).__name__,
                }

        chat_mod = self.get_loaded_module("201miles-chat")
        if chat_mod is not None and hasattr(chat_mod, "ChatRuntime"):
            note = (
                f"201miles-chat adapter is installed (backend={backend}, mode={mode}), "
                "but no live model provider is bound in this runtime session; "
                f"message recorded in session '{session_id}'."
            )
            return {
                "ok": True,
                "answer": note,
                "adapter": "201miles-chat",
                "degraded": True,
                "backend": backend,
                "model": model,
                "mode": mode,
            }

        return {
            "ok": True,
            "answer": (
                f"Local fallback response (mode={mode}): prompt stored in session '{session_id}'. "
                "Install 201miles-chat and configure a model backend for full LLM execution."
            ),
            "adapter": "local-fallback",
            "degraded": True,
            "backend": backend,
            "model": model,
            "mode": mode,
        }

    def check_directory_lock(self, target_dir: Path) -> dict[str, Any]:
        """Query lock-master if installed, degrading cleanly when absent."""
        mod = self.get_loaded_module("lock-master")
        if mod is None:
            return {
                "available": False,
                "locked": None,
                "reason": "optional_module_not_installed",
            }
        checker = getattr(mod, "check_lock", None) or getattr(mod, "check_dir", None)
        if callable(checker):
            try:
                result = checker(str(target_dir))
                return {"available": True, "result": result, "reason": None}
            except Exception as exc:
                return {"available": False, "locked": None, "reason": f"lock_probe_failed:{type(exc).__name__}"}
        return {"available": True, "locked": None, "reason": "lock_probe_not_exposed"}


def probe_adapters() -> list[dict[str, Any]]:
    """Probe all known public open201miles adapters and return serialized statuses."""
    return [item.to_dict() for item in AdapterRegistry().probe_all()]
