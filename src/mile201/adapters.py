"""Fail-safe optional adapter hooks for public open201miles modules."""

from __future__ import annotations

import importlib
import importlib.metadata as importlib_metadata
import importlib.util
import json
import os
import re
import shutil
import site
import stat
import subprocess
import sys
import sysconfig
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import unquote, urlsplit

from mile201.db import Mile201DB, ModuleUpdate
from mile201.gui_dist import GuiDistError, VerifiedGuiDist, configured_gui_dist, verify_gui_dist

_LEGACY_NAMESPACE = "ell" + "mos"


@dataclass(frozen=True)
class AdapterSpec:
    """Metadata describing an optional open201miles ecosystem module."""

    module_id: str
    role: str
    repo_url: str
    capabilities: tuple[str, ...]
    import_candidates: tuple[str, ...]
    dist_candidates: tuple[str, ...]
    requires_python: str | None = None
    requirement: str | None = None
    profile: str | None = None
    module_kind: str = "adapter"
    source_commit: str = ""
    version: str = ""
    expected_manifest_sha256: str | None = None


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
        requires_python=">=3.11",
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
        module_id="llm-note",
        role="Personal notes and logbook",
        repo_url="https://github.com/13upto200/llm-note",
        capabilities=("notes.local",),
        import_candidates=("llm_note",),
        dist_candidates=("llm-note",),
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
        import_candidates=(f"{_LEGACY_NAMESPACE}_scheduler", "miles201_scheduler", "scheduler_201"),
        dist_candidates=(f"{_LEGACY_NAMESPACE}-scheduler", "201miles-scheduler"),
    ),
    AdapterSpec(
        module_id="connectors",
        role="Portable messaging bridges (Telegram, Discord, Signal, Webhook)",
        repo_url="https://github.com/open201miles/connectors",
        capabilities=("connectors.messaging",),
        import_candidates=("connectors",),
        dist_candidates=(f"{_LEGACY_NAMESPACE}-connectors", "201miles-connectors", "connectors"),
    ),
)


# Source snapshot: open201miles/201miles-bundles@547b73fd, bundle id "marker".
# Provider pins were read locally from provider-pins.v1.json; no runtime network lookup is used.
MARKER_BUNDLE_SOURCE = "open201miles/201miles-bundles@547b73fd"
SUPPORTED_PROFILES = ("marker",)
MARKER_ADAPTER_SPECS: tuple[AdapterSpec, ...] = (
    AdapterSpec(
        module_id="mile201",
        role="Runtime host",
        repo_url="https://github.com/open201miles/mile201",
        capabilities=("runtime.host",),
        import_candidates=("mile201",),
        dist_candidates=("mile201",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        module_kind="runtime_host",
        source_commit="c2c707334130dd598f9dd72b52c94a0bc1c26b27",
        version="0.1.0",
    ),
    AdapterSpec(
        module_id=f"{_LEGACY_NAMESPACE}-system-gui",
        role="Shared operator GUI static distribution",
        repo_url="https://github.com/open201miles/201miles-universal-gui",
        capabilities=("gui.static.distribution", "gui.same-origin.client"),
        import_candidates=(),
        dist_candidates=(),
        requirement="required",
        profile="marker",
        module_kind="web_bundle",
        source_commit="bf29149bf161addf3c7ee4bd0d3b1199e9ece26c",
        version="0.2.45",
        expected_manifest_sha256="f920e14bf4451051b40d5abf7ccd2b7de73440fcd8adb818b1c315edbe8bc6cb",
    ),
    AdapterSpec(
        module_id="201miles-chat",
        role="Chat runtime",
        repo_url="https://github.com/open201miles/201miles-chat",
        capabilities=("chat.runtime", "runtime.model-backend", "runtime.tool-registry", "runtime.inference-queue-policy"),
        import_candidates=("miles201_chat",),
        dist_candidates=("201miles-chat",),
        requires_python=">=3.11",
        requirement="required",
        profile="marker",
        source_commit="bf23c11617fba5a2af2ccae9625afef7d21769c1",
    ),
    AdapterSpec(
        module_id=f"{_LEGACY_NAMESPACE}-scheduler",
        role="Scheduler",
        repo_url="https://github.com/open201miles/201miles-scheduler",
        capabilities=(
            "automation.schedule", "automation.lease", "automation.run-history", "automation.authority-receipt",
            "automation.targeted-tick", "automation.operator-control", "interval-misfire-policy",
        ),
        import_candidates=(f"{_LEGACY_NAMESPACE}_scheduler",),
        dist_candidates=(f"{_LEGACY_NAMESPACE}-scheduler",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        source_commit="db640590c29d1d702e6235e7febbff6988b1c106",
    ),
    AdapterSpec(
        module_id="assistant-core",
        role="Orders and notifications",
        repo_url="https://github.com/open201miles/assistant-core",
        capabilities=("messages.orders", "notifications.dispatch"),
        import_candidates=("assistant_core",),
        dist_candidates=("assistant-core",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        source_commit="e498c991090ab72b9ba32b2ac21b402b3be96936",
    ),
    AdapterSpec(
        module_id="task-master",
        role="Task selection",
        repo_url="https://github.com/open201miles/task-master",
        capabilities=("tasks.default", "tasks.workflow", "tasks.maintenance"),
        import_candidates=("taskplan",),
        dist_candidates=("taskplan",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        source_commit="f9ab4ee18ae46c11e4b6a1404b53309342b0731f",
    ),
    AdapterSpec(
        module_id="USMC",
        role="Curated memory",
        repo_url="https://github.com/open201miles/usmc",
        capabilities=("memory.curated", "memory.facade"),
        import_candidates=("usmc",),
        dist_candidates=("usmc",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        source_commit="0c949787b2c5181375aa74a3f7504ae0cc819643",
    ),
    AdapterSpec(
        module_id="GARDENER",
        role="Organic memory",
        repo_url="https://github.com/open201miles/gardener",
        capabilities=("memory.organic", "knowledge.index", "knowledge.search", "knowledge.search.default"),
        import_candidates=("gardener", "i18n", "seed", "sources", "search_gui", "sleep_union", "gardener_locales"),
        dist_candidates=("gardener-os",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        source_commit="70f2cc075ab0b64b01d2224760a6e4476a0b58da",
    ),
    AdapterSpec(
        module_id="policy-registry",
        role="Policy registry",
        repo_url="https://github.com/open201miles/policy-registry",
        capabilities=(
            "policy.registry", "policy.resolve", "policy.discovery", "delegation.candidate.resolve",
            "decision.location.pointers", "rule.append-only", "rule.audit-fields", "authority.mode-switch",
            "authority.interaction.resolve", "authority.project-mode", "decision.change.propose",
            "decision.change.adopt", "byum.decision-candidate.pointer",
        ),
        import_candidates=("policy_registry",),
        dist_candidates=("policy-registry",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        source_commit="a1e9e68855c23f9ad485b22b8dab05bad5f08609",
    ),
    AdapterSpec(
        module_id="lock-master",
        role="Lock coordination",
        repo_url="https://github.com/open201miles/lock-master",
        capabilities=("control.locks", "control.permissions"),
        import_candidates=(
            "bulk_lock", "lock_create", "lock_scan", "lock_status", "lock_utils", "permissions",
            "prune_stale_locks", "team_lock", "_lock_master_team",
        ),
        dist_candidates=("lock-master",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        source_commit="4ddcfd5eb5ad995e87a3e7f34042ce41cbce4ca8",
    ),
    AdapterSpec(
        module_id="connectors",
        role="Messaging connectors",
        repo_url="https://github.com/open201miles/connectors",
        capabilities=("connector.messaging", "connector.webhook"),
        import_candidates=("connectors",),
        dist_candidates=(f"{_LEGACY_NAMESPACE}-connectors",),
        requires_python=">=3.8",
        requirement="required",
        profile="marker",
        source_commit="22872fb7d51785034e81c27a4fd19d504713f3b2",
    ),
    AdapterSpec(
        module_id="ocean-resources",
        role="Resource management",
        repo_url="https://github.com/open201miles/201miles-resources",
        capabilities=(
            "control.resources.ram-distributor", "control.resources.model-scheduler", "control.resources.torch-arbiter",
            "control.resources.watchdog-hysteresis", "control.resources.inference-queue-policy",
            "control.resources.model-tuning-catalog",
        ),
        import_candidates=("ocean_resources",),
        dist_candidates=("ocean-resources",),
        requires_python=">=3.11",
        requirement="required",
        profile="marker",
        source_commit="f1ae3b1f26d302ea4c242f74b66fa2bc8d188ee7",
    ),
    AdapterSpec(
        module_id="201miles-agent-bridge",
        role="Agent integration",
        repo_url="https://github.com/open201miles/201miles-agent-bridge",
        capabilities=(
            "partner-registry", "pattern-routing", "health-check", "interaction-protocol", "config-adapter",
            "complexity-scoring",
        ),
        import_candidates=("miles201_agent_bridge",),
        dist_candidates=("201miles-agent-bridge",),
        requires_python=">=3.10",
        requirement="required",
        profile="marker",
        source_commit="03b7b8833d95a8de564b96cb7cce8041a53f08fa",
    ),
    AdapterSpec(
        module_id=f"{_LEGACY_NAMESPACE}-talk",
        role="Optional voice companion",
        repo_url="https://github.com/open201miles/201miles-talk",
        capabilities=("voice.companion-loop", "voice.turn-taking"),
        import_candidates=(f"{_LEGACY_NAMESPACE}_talk",),
        dist_candidates=(f"{_LEGACY_NAMESPACE}-talk",),
        requires_python=">=3.10",
        requirement="optional",
        profile="marker",
        source_commit="87f8bf2decf7c2a614eee07a22c4161de9d64227",
    ),
    # Optional profile components. A package probe does not opt a user into role
    # dispatch, start a tray or supply a source revision for the help links.
    AdapterSpec(
        module_id=f"{_LEGACY_NAMESPACE}-tray",
        role="Desktop tray controls",
        repo_url="https://github.com/open201miles/201miles-tray",
        capabilities=("system-tray",),
        import_candidates=(f"{_LEGACY_NAMESPACE}_tray",),
        dist_candidates=(f"{_LEGACY_NAMESPACE}-tray",),
        requires_python=">=3.11",
        requirement="optional",
        profile="marker",
    ),
    AdapterSpec(
        module_id="agents-heart",
        role="Agent assignment checks",
        repo_url="https://github.com/open201miles/agents-heart",
        capabilities=("control.agents.assignment-auth",),
        import_candidates=("agents_heart",),
        dist_candidates=("agents-heart",),
        requires_python=">=3.11",
        requirement="optional",
        profile="marker",
    ),
    AdapterSpec(
        module_id="clutch",
        role="Model selection",
        repo_url="https://github.com/open201miles/clutch",
        capabilities=("routing.model",),
        import_candidates=("clutch",),
        dist_candidates=("clutch-router",),
        requires_python=">=3.10",
        requirement="optional",
        profile="marker",
    ),
    # Not part of the bundle snapshot above: the host's own optional notes page uses it.
    AdapterSpec(
        module_id="llm-note",
        role="Optional personal notes and logbook",
        repo_url="https://github.com/13upto200/llm-note",
        capabilities=("notes.local",),
        import_candidates=("llm_note",),
        dist_candidates=("llm-note",),
        requires_python=">=3.10",
        requirement="optional",
        profile="marker",
        source_commit="641654d378c58c8c492b1da982f4de1901f5159e",
    ),
)


def _normalize_distribution_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).casefold()


def _discover_distribution(spec: AdapterSpec) -> tuple[str, importlib_metadata.Distribution] | None:
    """Find only a distribution explicitly named by this adapter specification."""
    for dist_name in spec.dist_candidates:
        try:
            dist = importlib_metadata.distribution(dist_name)
        except importlib_metadata.PackageNotFoundError:
            continue
        except Exception:
            continue
        actual_name = dist.metadata.get("Name") or dist_name
        if _normalize_distribution_name(actual_name) == _normalize_distribution_name(dist_name):
            return actual_name, dist
    return None


def _normalized_path_key(path: Path) -> str:
    normalized = os.path.normcase(os.path.normpath(str(path.resolve())))
    return normalized.casefold() if os.name == "nt" else normalized


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path_key = _normalized_path_key(path)
        root_key = _normalized_path_key(root)
        return os.path.commonpath((path_key, root_key)) == root_key
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _interpreter_site_paths() -> tuple[Path, ...]:
    candidates: list[str] = []
    try:
        candidates.extend(site.getsitepackages())
    except (AttributeError, OSError, TypeError):
        pass
    try:
        user_site = site.getusersitepackages()
        if isinstance(user_site, str):
            candidates.append(user_site)
    except (AttributeError, OSError, TypeError):
        pass
    try:
        paths = sysconfig.get_paths()
        candidates.extend(paths[key] for key in ("purelib", "platlib") if paths.get(key))
    except (OSError, TypeError):
        pass
    roots: dict[str, Path] = {}
    for candidate in candidates:
        try:
            path = Path(candidate).resolve()
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        roots[_normalized_path_key(path)] = path
    return tuple(roots.values())


def _is_site_directory_or_ancestor(path: Path) -> bool:
    """Reject site directories and broad roots that contain interpreter site paths."""
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return True
    if any(part.casefold() in {"site-packages", "dist-packages"} for part in resolved.parts):
        return True
    return any(
        _path_is_within(resolved, site_path) or _path_is_within(site_path, resolved)
        for site_path in _interpreter_site_paths()
    )


def _editable_source_root(dist: importlib_metadata.Distribution) -> Path | None:
    """Return the local project root recorded for a PEP 660 editable install."""
    try:
        direct_url = dist.read_text("direct_url.json")
        if not direct_url:
            return None
        data = json.loads(direct_url)
        dir_info = data.get("dir_info") if isinstance(data, dict) else None
        url = data.get("url") if isinstance(data, dict) else None
        if not isinstance(dir_info, dict) or dir_info.get("editable") is not True or not isinstance(url, str):
            return None
        parsed = urlsplit(url)
        if parsed.scheme.casefold() != "file" or parsed.query or parsed.fragment:
            return None
        if parsed.netloc and parsed.netloc.casefold() != "localhost":
            return None
        url_path = unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", url_path):
            url_path = url_path[1:]
        if not url_path:
            return None
        source_root = Path(url_path).resolve()
        if any(part.casefold() in {"site-packages", "dist-packages"} for part in source_root.parts):
            return None
        if any(_path_is_within(source_root, site_path) for site_path in _interpreter_site_paths()):
            return None
        return source_root if source_root.is_dir() else None
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _editable_import_roots(
    dist: importlib_metadata.Distribution,
    files: tuple[Any, ...],
) -> tuple[Path, ...]:
    """Collect local source roots for an editable distribution without executing its finder."""
    project_root = _editable_source_root(dist)
    if project_root is None:
        return ()

    roots = [] if _is_site_directory_or_ancestor(project_root) else [project_root]
    for item in files:
        relative = Path(str(item))
        if relative.suffix.casefold() != ".pth":
            continue
        try:
            pth_path = Path(dist.locate_file(item))
            lines = pth_path.read_text(encoding="utf-8").splitlines()
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        for line in lines:
            entry = line.strip()
            if not entry or entry.startswith("#") or re.match(r"^import(?:\s|$)", entry):
                continue
            try:
                source_root = Path(entry)
                if not source_root.is_absolute():
                    source_root = pth_path.parent / source_root
                source_root = source_root.resolve()
            except (OSError, RuntimeError, TypeError, ValueError):
                continue
            if not _is_site_directory_or_ancestor(source_root) and _path_is_within(source_root, project_root):
                roots.append(source_root)
    return tuple(roots)


def _distribution_owns_import(
    dist: importlib_metadata.Distribution,
    module_name: str,
    module_spec: Any,
) -> bool:
    """Require the import path to match this distribution's RECORD or editable source tree."""
    try:
        files = tuple(dist.files or ())
    except Exception:
        files = ()

    owned_path_keys: set[str] = set()
    for item in files:
        try:
            owned_path_keys.add(_normalized_path_key(Path(dist.locate_file(item))))
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
    editable_roots = _editable_import_roots(dist, files)

    origin = getattr(module_spec, "origin", None)
    if origin and origin not in {"built-in", "frozen"}:
        try:
            origin_path = Path(origin)
            if _normalized_path_key(origin_path) in owned_path_keys:
                return True
            return any(_path_is_within(origin_path, root) for root in editable_roots)
        except (OSError, RuntimeError, TypeError, ValueError):
            return False

    # Namespace packages have no origin; tie one of their search locations to a
    # recorded file from the same top-level package in this distribution.
    root_package = module_name.split(".", 1)[0]
    for location in getattr(module_spec, "submodule_search_locations", ()) or ():
        try:
            location_path = Path(location).resolve()
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        if any(_path_is_within(location_path, root) for root in editable_roots):
            return True
        for item in files:
            parts = Path(str(item)).parts
            if not parts or parts[0] != root_package:
                continue
            try:
                file_path = Path(dist.locate_file(item)).resolve()
            except (OSError, RuntimeError, TypeError, ValueError):
                continue
            if _path_is_within(file_path, location_path):
                return True
    return False


def _runtime_python_version() -> tuple[int, int]:
    return sys.version_info[:2]


def _python_floor(requires_python: str | None) -> tuple[int, int] | None:
    if not requires_python:
        return None
    match = re.fullmatch(r"\s*>=\s*(\d+)\.(\d+)\s*", requires_python)
    if match is None:
        raise ValueError("unsupported_requires_python")
    return int(match.group(1)), int(match.group(2))


def _python_floor_reason(floor: tuple[int, int]) -> str:
    return f"requires_python_{floor[0]}_{floor[1]}"


def _import_error(mod_name: str) -> str | None:
    """A file that can be found may still fail to load, for example when a package misses parts."""
    try:
        importlib.import_module(mod_name)
    except (Exception, SystemExit) as exc:
        return type(exc).__name__
    return None


def _readme_languages(workspace: Path | None, module_id: str, commit: str) -> tuple[str, ...]:
    """Look up only the two fixed names in the installed commit, never in the working copy."""
    if workspace is None:
        return ()
    module = workspace / "modules" / module_id
    git_dir = module / ".git"
    try:
        # A missing repository (e.g. archive-only installation) is not evidence of a README.
        for directory in (module.parent, module, git_dir, git_dir / "objects", git_dir / "objects/info"):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return ()
        if any(os.path.lexists(git_dir / path) for path in
               ("commondir", "objects/info/alternates", "objects/info/http-alternates")):
            return ()
        git = shutil.which("git")
        if not git:
            return ()
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH="1",
                   GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="")
        rows = subprocess.run(
            [git, "--git-dir=.git", "--no-replace-objects", "--no-optional-locks", "-c", "core.fsmonitor=false",
             "ls-tree", "-l", commit, "--", "README.md", "README_de.md"],
            cwd=module, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=2, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return ()
    files = {parts[4] for line in rows if len(parts := line.split()) == 5
             and parts[0] in (b"100644", b"100755") and parts[1] == b"blob" and parts[3].isdigit() and parts[3] != b"0"}
    return tuple(lang for lang, name in (("en", b"README.md"), ("de", b"README_de.md")) if name in files)


class AdapterRegistry:
    """Discovers and invokes optional open201miles adapters with fail-safe degradation."""

    def __init__(
        self,
        specs: tuple[AdapterSpec, ...] | None = None,
        *,
        profile: str | None = None,
        gui_dist_dir: Path | str | None = None,
        custom_probes: dict[str, Callable[[AdapterSpec], AdapterStatus]] | None = None,
        chat_handler: Callable[[str, str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        if profile is not None and profile not in SUPPORTED_PROFILES:
            supported = ", ".join(SUPPORTED_PROFILES)
            raise ValueError(f"unknown_profile:{profile}; supported_profiles:{supported}")
        self._default_marker = profile == "marker" and specs is None
        self._bound_readmes: dict[str, tuple[str, ...]] = {}
        self._bound_gui = False
        if specs is None:
            specs = MARKER_ADAPTER_SPECS if profile == "marker" else PUBLIC_ADAPTER_SPECS
        self._profile = profile
        self._specs = {spec.module_id: spec for spec in specs}
        self._custom_probes: dict[str, Callable[[AdapterSpec], AdapterStatus]] = dict(custom_probes or {})
        self._loaded_modules: dict[str, Any] = {}
        self._chat_handler = chat_handler
        self._gui_dist_dir = configured_gui_dist(gui_dist_dir)
        self._just_verified_gui: VerifiedGuiDist | None = None

    def bind_installation(self, sources: Mapping[str, str], root: Path | None, dist: VerifiedGuiDist | None,
                          *, workspace: Path | None = None) -> None:
        """Bind built-in marker metadata to this launch, without changing custom probe contracts."""
        if not self._default_marker:
            return
        self._bound_readmes.clear()
        self._bound_gui = False
        for spec in MARKER_ADAPTER_SPECS:
            if spec.module_kind != "web_bundle":
                commit = sources.get(spec.module_id)
                if isinstance(commit, str) and commit != "0" * 40 and re.fullmatch(r"[a-f0-9]{40}", commit):
                    self._bound_readmes[spec.module_id] = _readme_languages(workspace, spec.module_id, commit)
                else:
                    commit = ""
                current = replace(spec, source_commit=commit)
            elif dist is not None and root == self._gui_dist_dir and dist.release_pin_verified is True:
                # The launcher has verified the operator-supplied digest against these exact bytes.
                # Subsequent probes must still read and validate the files against that same digest.
                self._bound_gui = True
                digest = sha256(dist.manifest).hexdigest()
                version = json.loads(dist.manifest).get("version")
                if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", version):
                    version = spec.version if digest == spec.expected_manifest_sha256 else ""
                current = replace(spec, expected_manifest_sha256=digest, source_commit=dist.source_commit, version=version)
            else:
                # Keep the catalog integrity requirement. Its source is not proof of an installation.
                current = replace(spec, source_commit="", version="")
            self._specs[spec.module_id] = current

    def reuse_verified_gui(self, root: Path | None, dist: VerifiedGuiDist | None) -> None:
        """Let the next GUI probe use a check that just ran. Later probes read the files again."""
        self._just_verified_gui = dist if root == self._gui_dist_dir else None

    @property
    def module_ids(self) -> list[str]:
        return list(self._specs.keys())

    @property
    def profile(self) -> str | None:
        return self._profile

    @property
    def specs(self) -> tuple[AdapterSpec, ...]:
        return tuple(self._specs.values())

    def composition_summary(self, availability: Mapping[str, bool]) -> dict[str, Any]:
        if self._profile is None:
            return {
                "profile": None,
                "state": "not_configured",
                "all_required_available": None,
                "missing_required": [],
                "reason": "no_profile_specified",
            }
        required_ids = [spec.module_id for spec in self._specs.values() if spec.requirement == "required"]
        missing = [module_id for module_id in required_ids if not availability.get(module_id, False)]
        return {
            "profile": self._profile,
            "state": "ready" if not missing else "missing_required",
            "all_required_available": not missing,
            "missing_required": missing,
            "reason": None if not missing else "required_modules_unavailable",
        }

    def module_api_snapshot(self, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Return only this registry's modules, with additive probe and composition fields."""
        by_id = {row["id"]: row for row in rows}
        modules: list[dict[str, Any]] = []
        for spec in self._specs.values():
            row = by_id.get(spec.module_id)
            if row is None:
                continue
            detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
            reason = detail.get("reason")
            if (
                self._profile and spec.requirement == "optional" and reason == "optional_module_not_installed"
                and spec.module_id not in self._bound_readmes
            ):
                continue
            item = dict(row)
            item["available"] = row.get("status") == "available"
            item["reason"] = reason
            item["required"] = spec.requirement == "required" if spec.requirement else None
            item["profile"] = spec.profile
            item["module_kind"] = spec.module_kind
            item["requires_python"] = spec.requires_python
            item["import_names"] = list(spec.import_candidates)
            item["distribution_names"] = list(spec.dist_candidates)
            item["source_commit"] = spec.source_commit or None
            if self._default_marker:
                # The catalog and persisted probe details are never proof of installation.
                git = spec.module_id in self._bound_readmes
                archive = self._bound_gui and spec.module_kind == "web_bundle" and item["available"]
                item["installation_kind"] = "git" if git else "gui_archive" if archive else None
                item["readme_languages"] = list(self._bound_readmes.get(spec.module_id, ()))
                if not (git or archive):
                    item["source_commit"] = None
            modules.append(item)
        if self._profile is None:
            modules.sort(key=lambda item: item["id"])
        composition = self.composition_summary({item["id"]: item["available"] for item in modules})
        return modules, composition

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

        try:
            floor = _python_floor(spec.requires_python)
        except ValueError:
            return AdapterStatus(
                module_id=spec.module_id,
                role=spec.role,
                repo_url=spec.repo_url,
                available=False,
                state="degraded",
                package_name=spec.dist_candidates[0] if self._profile and spec.dist_candidates else "",
                capabilities=list(spec.capabilities),
                reason="unsupported_requires_python",
            )
        if floor is not None and _runtime_python_version() < floor:
            # A Python requirement explains an installed or receipt-bound module.
            # It is not evidence that an optional distribution exists.
            missing_optional = (
                self._profile and spec.requirement == "optional"
                and module_id not in self._bound_readmes
                and module_id not in self._custom_probes
                and _discover_distribution(spec) is None
            )
            return AdapterStatus(
                module_id=spec.module_id,
                role=spec.role,
                repo_url=spec.repo_url,
                available=False,
                state="unavailable",
                package_name=spec.dist_candidates[0] if self._profile and spec.dist_candidates else "",
                capabilities=list(spec.capabilities),
                reason="optional_module_not_installed" if missing_optional else _python_floor_reason(floor),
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

        if spec.module_kind == "runtime_host":  # This very process, wherever its source lies.
            return AdapterStatus(
                module_id=spec.module_id,
                role=spec.role,
                repo_url=spec.repo_url,
                available=True,
                state="available",
                package_name=spec.module_id,
                import_name=__package__,
                version=spec.version,
                capabilities=list(spec.capabilities),
            )

        if spec.module_kind == "web_bundle":
            if self._gui_dist_dir is None:
                return AdapterStatus(
                    module_id=spec.module_id,
                    role=spec.role,
                    repo_url=spec.repo_url,
                    available=False,
                    state="unavailable",
                    package_name=spec.module_id,
                    version=spec.version,
                    capabilities=list(spec.capabilities),
                    reason="web_bundle_not_configured",
                )
            try:
                verified, self._just_verified_gui = self._just_verified_gui, None
                if verified is None or sha256(verified.manifest).hexdigest() != spec.expected_manifest_sha256:
                    verified = verify_gui_dist(
                        self._gui_dist_dir,
                        expected_manifest_sha256=spec.expected_manifest_sha256,
                    )
            except (GuiDistError, OSError) as exc:
                reason = str(exc) if isinstance(exc, GuiDistError) else f"web_bundle_probe_failed:{type(exc).__name__}"
                return AdapterStatus(
                    module_id=spec.module_id,
                    role=spec.role,
                    repo_url=spec.repo_url,
                    available=False,
                    state="degraded",
                    package_name=spec.module_id,
                    version=spec.version,
                    capabilities=list(spec.capabilities),
                    reason=reason,
                )
            if verified is None:
                return AdapterStatus(
                    module_id=spec.module_id,
                    role=spec.role,
                    repo_url=spec.repo_url,
                    available=False,
                    state="unavailable",
                    package_name=spec.module_id,
                    version=spec.version,
                    capabilities=list(spec.capabilities),
                    reason="web_bundle_not_configured",
                )
            return AdapterStatus(
                module_id=spec.module_id,
                role=spec.role,
                repo_url=spec.repo_url,
                available=True,
                state="available",
                package_name=spec.module_id,
                version=spec.version,
                capabilities=list(spec.capabilities),
            )

        discovered = _discover_distribution(spec)
        if discovered is None:
            return AdapterStatus(
                module_id=spec.module_id,
                role=spec.role,
                repo_url=spec.repo_url,
                available=False,
                state="unavailable",
                capabilities=list(spec.capabilities),
                reason="optional_module_not_installed",
            )
        package_name, dist = discovered
        version = dist.version or ""
        found_unowned_import = False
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
                    package_name=package_name,
                    import_name=mod_name,
                    version=version,
                    capabilities=list(spec.capabilities),
                    reason=f"find_spec_failed:{type(exc).__name__}",
                )
            if found is None:
                continue
            if not _distribution_owns_import(dist, mod_name, found):
                found_unowned_import = True
                continue
            if error := _import_error(mod_name):
                return AdapterStatus(
                    module_id=spec.module_id,
                    role=spec.role,
                    repo_url=spec.repo_url,
                    available=False,
                    state="degraded",
                    package_name=package_name,
                    import_name=mod_name,
                    version=version,
                    capabilities=list(spec.capabilities),
                    reason=f"import_failed:{error}",
                )
            return AdapterStatus(
                module_id=spec.module_id,
                role=spec.role,
                repo_url=spec.repo_url,
                available=True,
                state="available",
                package_name=package_name,
                import_name=mod_name,
                version=version,
                capabilities=list(spec.capabilities),
                reason=None,
            )

        return AdapterStatus(
            module_id=spec.module_id,
            role=spec.role,
            repo_url=spec.repo_url,
            available=False,
            state="unavailable",
            package_name=package_name,
            version=version,
            capabilities=list(spec.capabilities),
            reason="installed_import_not_owned" if found_unowned_import else "installed_but_not_importable",
        )

    def probe_all(self) -> list[AdapterStatus]:
        return [self.probe_one(module_id) for module_id in self._specs]

    def sync_to_db(self, db: Mile201DB) -> list[dict[str, Any]]:
        statuses = self.probe_all()
        updates = []
        for item in statuses:
            spec = self._specs[item.module_id]
            package_name = item.package_name
            if self._profile is not None and not package_name:
                package_name = item.import_name or (
                    spec.dist_candidates[0] if spec.dist_candidates else spec.module_id
                )
            update = ModuleUpdate(
                module_id=item.module_id,
                kind=spec.module_kind,
                package_name=package_name,
                version=item.version,
                enabled=item.available,
                status=item.state,
                capabilities=item.capabilities,
                detail={
                    "role": item.role,
                    "repo_url": item.repo_url,
                    "import_name": item.import_name,
                    "reason": item.reason,
                    "required": spec.requirement == "required" if spec.requirement else None,
                    "profile": spec.profile,
                    "requires_python": spec.requires_python,
                    "import_candidates": list(spec.import_candidates),
                    "distribution_candidates": list(spec.dist_candidates),
                    "module_kind": spec.module_kind,
                    "source_commit": spec.source_commit or None,
                },
            )
            updates.append(update)
        return db.upsert_modules(updates)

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
