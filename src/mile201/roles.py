"""Read public module roles from explicitly bound workspace Git objects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from mile201.adapters import _LEGACY_NAMESPACE
from mile201.device_auth import request_device_id
from mile201.role_hints import MAP_FILE, module_hints
from mile201.skill_registry import SKILL_ID, SKILL_REPOSITORY, SKILL_SOURCE, skill_roles

MODULE_MANIFEST = f"{_LEGACY_NAMESPACE}-module.v2.json"
INSTALL_SCHEMA = f"{_LEGACY_NAMESPACE}.open-ocean-install-state.v1"
REPORT_SCHEMA = f"{_LEGACY_NAMESPACE}.open-ocean-up-report.v1"
LIBRARY_SCHEMA = f"{_LEGACY_NAMESPACE}.agent-library.v1"
MODULE_SCHEMA = f"{_LEGACY_NAMESPACE}.module.v2"
ROLE_FILE_SCHEMA = "mile201.role-library.v1"
ORIGIN_SCHEMA = "bach.module-role-origin.v1"
MODULE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
ROLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
SHA = re.compile(r"[0-9a-f]{40}")
MAX_PROMPT_BYTES = 64 * 1024
ROLE_FIELDS = {"id", "module_id", "role_id", "source_revision", "label", "prompt_text", "draft_available"}


class RoleUnavailable(ValueError):
    """Bounded reason for unverified role metadata."""


def _repository(module_id: str) -> str:
    return f"https://github.com/open201miles/{module_id}"


def _same_repository(value, module_id: str) -> bool:
    return isinstance(value, str) and value.removesuffix(".git") == _repository(module_id)


def _object_mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _plain(path: Path, *, directory: bool) -> None:
    mode = path.lstat()
    shape = stat.S_ISDIR if directory else stat.S_ISREG
    if not shape(mode.st_mode) or (
        getattr(mode, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise RoleUnavailable("role_source_not_regular")


def _literal_parts(path: str) -> list[str]:
    parts = path.split("/")
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", part) or part in {".", ".."} for part in parts):
        raise RoleUnavailable("role_prompt_reference_invalid")
    return parts


def _declared_pins(pins: tuple[str, ...]) -> dict[str, str]:
    result: dict[str, str] = {}
    for spec in pins:
        module_id, _, commit = spec.partition("=")
        if not MODULE_ID.fullmatch(module_id) or not SHA.fullmatch(commit) or module_id in result:
            raise RoleUnavailable(f"role_binding_invalid: {module_id[:80]!r} (one lowercase module ID and its full commit)")
        result[module_id] = commit
    return result


def installed_module_sources(workspace: Path | None, repositories: dict[str, str]) -> dict[str, str]:
    """Report the installer's verified bindings. This metadata never grants access to a role or executable."""
    if workspace is None:
        return {}
    try:
        return _installed_pins(workspace, repositories=repositories)
    except (OSError, ValueError, RecursionError):
        return {}


def _read_document(data: bytes | str) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate role document key")
            result[key] = value
        return result

    def reject_constant(_value):
        raise ValueError("invalid JSON value")

    return _object_mapping(json.loads(data, object_pairs_hook=unique, parse_constant=reject_constant))


def _installed_transaction(workspace: Path) -> dict:
    receipt = workspace / "ocean.install.json"
    try:
        _plain(receipt, directory=False)
    except FileNotFoundError as exc:
        raise RoleUnavailable("role_binding_missing") from exc
    with receipt.open("rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise RoleUnavailable("role_binding_invalid")
    document = _read_document(raw)
    expected_workspace = os.path.normcase(os.path.normpath(str(workspace)))
    recorded_workspace = document.get("workspace")
    transaction = _object_mapping(_object_mapping(document.get("plan")).get("transaction"))
    components = transaction.get("components")
    if (
        document.get("schema") != INSTALL_SCHEMA
        or not isinstance(recorded_workspace, str)
        or os.path.normcase(os.path.normpath(recorded_workspace)) != expected_workspace
        or transaction.get("schema") != REPORT_SCHEMA or transaction.get("apply") is not True
        or not isinstance(components, list)
    ):
        raise RoleUnavailable("role_binding_invalid")

    return transaction


def _installed_pins(
    workspace: Path, *, transaction: dict | None = None, repositories: dict[str, str] | None = None,
) -> dict[str, str]:
    components = (transaction if transaction is not None else _installed_transaction(workspace))["components"]
    pins: dict[str, str] = {}
    for item in components:
        component = _object_mapping(item)
        detail = _object_mapping(component.get("detail"))
        binding = _object_mapping(detail.get("binding"))
        proof = _object_mapping(binding.get("verification"))
        module_id = binding.get("catalog_id")
        commit = binding.get("commit")
        if not isinstance(module_id, str):
            continue
        if repositories is None:
            # Role discovery only accepts canonical module IDs. Inventory also knows
            # about legacy IDs and renamed repositories from the host's own catalog.
            if not MODULE_ID.fullmatch(module_id):
                continue
            repository = _repository(module_id)
        else:
            repository = repositories.get(module_id)
            if not repository:
                continue
        if (
            component.get("kind") == "module" and component.get("status") == "resolved"
            and binding.get("provider_verified") is True
            and component.get("ref") == f"module:{module_id}" and binding.get("placement_id") == module_id
            and binding.get("provider_manifest") == MODULE_MANIFEST
            and isinstance(commit, str) and SHA.fullmatch(commit)
            and isinstance(binding.get("repository"), str) and binding["repository"].removesuffix(".git") == repository
            and proof.get("provider_id") == module_id and proof.get("head") == commit
            and isinstance(proof.get("repository"), str) and proof["repository"].removesuffix(".git") == repository
        ):
            if module_id in pins:
                raise RoleUnavailable("role_binding_invalid")
            pins[module_id] = commit
    if not pins and transaction is None:
        raise RoleUnavailable("role_binding_missing")
    return pins


class _PinnedGit:
    def __init__(self, module: Path, module_id: str, commit: str) -> None:
        self.module = module
        self.binary = shutil.which("git")
        if self.binary is None:
            raise RoleUnavailable("role_git_unavailable")
        _plain(module.parent, directory=True)
        _plain(module, directory=True)
        git_dir = module / ".git"
        _plain(git_dir, directory=True)
        for directory in ("objects", "objects/info", "objects/pack", "refs"):
            _plain(git_dir / directory, directory=True)
        for file in ("config", "HEAD"):
            _plain(git_dir / file, directory=False)
        for path in (git_dir / "commondir", git_dir / "objects/info/alternates", git_dir / "objects/info/http-alternates"):
            if path.exists() or path.is_symlink():
                raise RoleUnavailable("role_git_external_storage")
        origin = self._run("config", "--local", "--no-includes", "--get-all", "remote.origin.url")
        if not _same_repository(origin.decode("utf-8").strip(), module_id):
            raise RoleUnavailable("role_origin_mismatch")
        self._pin = commit
        self._reader: subprocess.Popen | None = None
        self._watchdog: threading.Timer | None = None
        self._trees: dict[str, dict[bytes, tuple[bytes, str]]] = {}

    def read_root(self, *, require_head: bool = False) -> None:
        if require_head and self._run("rev-parse", "--verify", "HEAD").decode("ascii").strip() != self._pin:
            raise RoleUnavailable("role_binding_invalid")
        raw = self._read_object(self._pin, "commit", 256 * 1024)
        root = raw.split(b"\n", 1)[0].removeprefix(b"tree ").decode("ascii")
        if not SHA.fullmatch(root):
            raise RoleUnavailable("role_git_object_invalid")
        self.root_tree = root

    def _command(self, *args: str) -> list[str]:
        return [self.binary, "--no-replace-objects", "-c", "protocol.allow=never", *args]

    @staticmethod
    def _environment() -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
        return env

    def _run(self, *args: str) -> bytes:
        try:
            return subprocess.run(
                self._command(*args),
                cwd=self.module, env=self._environment(), stdin=subprocess.DEVNULL, capture_output=True, timeout=4, check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise RoleUnavailable("role_git_read_failed") from exc

    def _open_reader(self) -> subprocess.Popen:
        # Keep the object stream only for one verification of one module. A
        # subsequent dispatch must obtain fresh evidence even for the same pin.
        if self._reader is None:
            self._reader = subprocess.Popen(
                self._command("cat-file", "--batch"), cwd=self.module, env=self._environment(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._watchdog = threading.Timer(4, self._reader.kill)
            self._watchdog.start()
        return self._reader

    def close(self, *, abort: bool = False) -> None:
        process, timer = self._reader, self._watchdog
        self._reader = self._watchdog = None
        if process is None:
            return
        try:
            with process:
                if abort:
                    process.kill()
                process.stdin.close()
                code = process.wait()
            if code and not abort:
                raise RoleUnavailable("role_git_read_failed")
        finally:
            if timer:
                timer.cancel()
                timer.join()

    def _read_object(self, oid: str, kind: str, limit: int) -> bytes:
        if not SHA.fullmatch(oid):
            raise RoleUnavailable("role_git_object_invalid")
        try:
            process = self._open_reader()
            # Resolve HEAD only for the root commit. Every child uses its exact
            # parent-supplied ID. The expected commit ID remains the install pin.
            request = b"HEAD" if kind == "commit" else oid.encode("ascii")
            process.stdin.write(request + b"\n")
            process.stdin.flush()
            return self._checked_object(process.stdout, oid, kind, limit)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # A partial frame (including an oversized prompt) must not be
            # interpreted as the next object's header. Never drain its payload.
            self.close(abort=True)
            if isinstance(exc, RoleUnavailable):
                raise
            raise RoleUnavailable("role_git_read_failed") from exc

    @staticmethod
    def _checked_object(stream, oid: str, kind: str, limit: int) -> bytes:
        prefix = f"{oid} {kind} ".encode("ascii")
        line = stream.readline(128)
        if kind == "commit":
            if line == b"HEAD missing\n":
                raise RoleUnavailable("role_git_read_failed")
            actual = line.partition(b" ")[0]
            if re.fullmatch(rb"[0-9a-f]{40}", actual) and actual != oid.encode("ascii"):
                raise RoleUnavailable("role_pin_mismatch")
        count = line[len(prefix):-1]
        if not line.startswith(prefix) or not line.endswith(b"\n") or not count.isdigit():
            raise RoleUnavailable("role_git_object_invalid")
        size = int(count)
        if size > limit:
            raise RoleUnavailable("role_git_object_too_large")
        data = stream.read(size)
        header = f"{kind} {len(data)}\0".encode("ascii")
        if len(data) != size or stream.read(1) != b"\n" or hashlib.sha1(header + data, usedforsecurity=False).hexdigest() != oid:
            raise RoleUnavailable("role_git_object_invalid")
        return data

    def _tree(self, oid: str) -> dict[bytes, tuple[bytes, str]]:
        if oid not in self._trees:
            raw = self._read_object(oid, "tree", 512 * 1024)
            entries = {}
            left = 0
            while left < len(raw):
                space = raw.index(b" ", left)
                end = raw.index(b"\0", space)
                target = raw[end + 1:end + 21]
                if len(target) != 20:
                    raise RoleUnavailable("role_git_object_invalid")
                entries[raw[space + 1:end]] = (raw[left:space], target.hex())
                left = end + 21
            self._trees[oid] = entries
        return self._trees[oid]

    def has_root_entry(self, filename: str) -> bool:
        return filename.encode() in self._tree(self.root_tree)

    def text(self, path: str, *, limit: int) -> str:
        parts = _literal_parts(path)
        oid = self.root_tree
        for index, part in enumerate(parts):
            expected_mode = b"100644" if index == len(parts) - 1 else b"40000"
            match = self._tree(oid).get(part.encode())
            if match is None or match[0] != expected_mode:
                raise RoleUnavailable("role_path_not_regular_blob")
            oid = match[1]
        text = self._read_object(oid, "blob", limit).decode("utf-8")
        if "\0" in text:
            raise RoleUnavailable("role_blob_not_text")
        return text.replace("\r\n", "\n").replace("\r", "\n")


def _declares_no_roles(manifest: Path) -> bool:
    """Skip the slow Git check for modules without roles. An edited file can hide roles, never add any."""
    try:
        with manifest.open("rb") as stream:
            return not _read_document(stream.read(256 * 1024)).get("roles")
    except (OSError, ValueError):
        return False


def _module_roles(workspace: Path, module_id: str, commit: str) -> list[dict]:
    if _declares_no_roles(workspace / "modules" / module_id / MODULE_MANIFEST):
        return []
    with closing(_PinnedGit(workspace / "modules" / module_id, module_id, commit)) as source:
        source.read_root()
        return _bound_module_roles(source, module_id, commit)


def installed_public_manifest(workspace: Path, module_id: str) -> tuple[str, dict]:
    """Bind the install receipt to the active checkout and to the exact committed public manifest."""
    if not MODULE_ID.fullmatch(module_id) or workspace.resolve(strict=True) != workspace:
        raise RoleUnavailable("role_binding_invalid")
    transaction = _installed_transaction(workspace)
    if _object_mapping(transaction.get("verify")).get("all_ok") is not True:
        raise RoleUnavailable("role_binding_invalid")
    revision = _installed_pins(workspace, transaction=transaction).get(module_id)
    if revision is None:
        raise RoleUnavailable("role_binding_missing")
    folder = workspace / "modules" / module_id
    _plain(folder.parent, directory=True)
    _plain(folder, directory=True)
    manifest = folder / MODULE_MANIFEST
    _plain(manifest, directory=False)
    limit = 256 * 1024
    with manifest.open("rb") as stream:
        active = stream.read(limit + 1)
    if len(active) > limit:
        raise RoleUnavailable("role_binding_invalid")
    with closing(_PinnedGit(folder, module_id, revision)) as source:
        source.read_root(require_head=True)
        text = source.text(MODULE_MANIFEST, limit=limit)
        if active.decode("utf-8").replace("\r\n", "\n") != text:
            raise RoleUnavailable("role_binding_invalid")
        return revision, _public_manifest(text, module_id)


def _public_manifest(text: str, module_id: str) -> dict:
    manifest = _read_document(text)
    authority = _object_mapping(manifest.get("source_of_truth"))
    if (
        manifest.get("schema") != MODULE_SCHEMA or manifest.get("id") != module_id
        or manifest.get("visibility") != "public" or authority.get("type") != "git-repository"
        or authority.get("path") != "." or not _same_repository(authority.get("repository"), module_id)
    ):
        raise RoleUnavailable("role_manifest_not_public_bound")
    return manifest


def _bound_module_roles(source: _PinnedGit, module_id: str, commit: str) -> list[dict]:
    manifest = _public_manifest(source.text(MODULE_MANIFEST, limit=256 * 1024), module_id)
    roles = manifest.get("roles", [])
    if not isinstance(roles, list) or len(roles) > 64:
        raise RoleUnavailable("role_manifest_invalid")
    result = []
    seen = set()
    for candidate in roles:
        role = _object_mapping(candidate)
        role_id, label, reference = role.get("id"), role.get("label"), role.get("prompt")
        if (
            not isinstance(role_id, str) or not ROLE_ID.fullmatch(role_id) or role_id in seen
            or not isinstance(label, str) or not label.strip() or len(label) > 160 or not label.isprintable()
            or not isinstance(reference, str) or len(reference) > 512
        ):
            raise RoleUnavailable("role_manifest_invalid")
        seen.add(role_id)
        providers = role.get("providers", [])
        if not isinstance(providers, list) or len(providers) > 16 or not all(
            isinstance(name, str) and ROLE_ID.fullmatch(name) for name in providers
        ):
            raise RoleUnavailable("role_manifest_invalid")
        modes = role.get("modes", [])
        request = role.get("request", "")
        if (not isinstance(modes, list) or len(modes) > 32 or not all(
                isinstance(name, str) and ROLE_ID.fullmatch(name) for name in modes)
                or len(set(modes)) != len(modes) or len(set(providers)) != len(providers)
                or not isinstance(request, str) or len(request) > 4096 or (request and not request.isprintable())):
            raise RoleUnavailable("role_manifest_invalid")
        if Path(reference).suffix.lower() not in (".md", ".txt"):
            raise RoleUnavailable("role_prompt_reference_invalid")
        _literal_parts(reference)
        try:
            prompt = source.text(reference, limit=MAX_PROMPT_BYTES)
        except (RoleUnavailable, ValueError):
            prompt = ""
        result.append({
            "id": f"{module_id}:{role_id}", "module_id": module_id, "role_id": role_id,
            "source": "module_manifest_role", "origin": "manifest", "repository": _repository(module_id),
            "source_revision": commit, "label": label, "prompt": reference, "prompt_text": prompt,
            "component_id": f"module:{module_id}", "modes": modes, "request": request,
            "providers": providers, "draft_available": bool(prompt.strip()),
        })
    if source.has_root_entry(MAP_FILE):
        try:
            hints = module_hints(_read_document(source.text(MAP_FILE, limit=64 * 1024)), module_id, seen)
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise RoleUnavailable("role_routing_invalid") from exc
        for item in result:
            if item["role_id"] in hints:
                item["routing"] = hints[item["role_id"]]
    return result


class RoleLibrary:
    def __init__(
        self, workspace: Path | None, declared_pins: tuple[str, ...], exported: list[dict] | None = None,
    ) -> None:
        self.workspace = workspace
        self.declared_pins = declared_pins
        self.exported = exported is not None
        self._stamp = None
        self.roles: list[dict] = exported or []
        self.unavailable: dict[str, str] = {}
        self.reason: str | None = None
        if exported is not None:
            return
        try:
            if workspace is None:
                raise RoleUnavailable("role_workspace_missing")
            workspace = workspace.resolve(strict=True)
            if declared_pins:
                pins = _declared_pins(declared_pins)
            else:
                transaction = _installed_transaction(workspace)
                pins = _installed_pins(workspace, transaction=transaction)
                self.roles, self.unavailable = skill_roles(workspace, transaction)
                if not pins and not self.roles and not self.unavailable:
                    raise RoleUnavailable("role_binding_missing")
        except RoleUnavailable as exc:
            self.reason = str(exc)
            return
        except (OSError, ValueError, RecursionError):
            self.reason = "role_binding_invalid"
            return
        for module_id, commit in pins.items():
            try:
                self.roles.extend(_module_roles(workspace, module_id, commit))
            except RoleUnavailable as exc:
                self.unavailable[module_id] = str(exc)
            except (OSError, ValueError, RecursionError):
                self.unavailable[module_id] = "role_source_unavailable"
        if self.unavailable and not self.roles:
            self.reason = "role_sources_unavailable"
        self._stamp = self._metadata()

    def current(self, *, verify: bool = False) -> RoleLibrary:
        """The verified export is the installation for a Git-free host.

        Plain status reads reuse the initial proof while installation metadata is
        unchanged. Actual dispatch and fresh library selections re-read Git objects.
        A transient failure never overwrites the owner's saved role or its proof.
        """
        if self.workspace is None or self.exported:
            return self
        if not verify and self._stamp is not None and self._stamp == self._metadata():
            return self
        return RoleLibrary(self.workspace, self.declared_pins)

    def _metadata(self) -> tuple | None:
        if not self.workspace or self.reason or self.unavailable:
            return None
        files = [self.workspace]
        for role in self.roles:
            if role.get("source") == SKILL_SOURCE:
                directory = self.workspace / "skills" / role["skill_id"]
                files.extend([directory.parent, directory, directory / "SKILL.md"])
                # Only directly installed prompts participate in this cheap metadata check.
                if role["prompt"].split("/")[-2] != role["skill_id"]:
                    return None
                files.append(directory / Path(role["prompt"]).name)
        if not self.declared_pins:
            files.append(self.workspace / "ocean.install.json")
        for module_id in {r["module_id"] for r in self.roles if r["source"] == "module_manifest_role"}:
            module = self.workspace / "modules" / module_id
            git = module / ".git"
            files.extend([module.parent, module, module / MODULE_MANIFEST, git, git / "config", git / "HEAD"])
            # HEAD may follow a branch instead of a detached pin.
            try:
                _plain(git / "HEAD", directory=False)
                with (git / "HEAD").open("rb") as stream:
                    head = stream.read(1024).strip()
                if head.startswith(b"ref: "):
                    parts = _literal_parts(head[5:].decode("ascii"))
                    if parts[:2] != ["refs", "heads"]:
                        return None
                    files.append(git.joinpath(*parts))
            except (OSError, ValueError):
                return None
        try:
            return tuple((s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                         for s in (path.lstat() for path in files))
        except OSError:
            return None

    def source_reason(self, snapshot: dict, *, verify: bool = False) -> str | None:
        """A copied draft can have no origin envelope but still has its verified source."""
        origin = _object_mapping(snapshot.get("module_role_origin"))
        proof = _object_mapping(snapshot.get("verified_module_role_source"))
        if not origin and not proof:
            return None
        repository = proof.get("repository")
        if not isinstance(repository, str) or not proof.get("source_revision"):
            return "agent_role_source_unavailable"
        skill = proof.get("skill_id")
        if skill is not None:
            if not isinstance(skill, str) or not SKILL_ID.fullmatch(skill) or repository != SKILL_REPOSITORY:
                return "agent_role_source_unavailable"
            module_id = f"skill:{skill}"
            # A derived blueprint can omit its display origin. A shared prompt is
            # never evidence that a different role may take over its assignment.
            role_id = proof.get("role_id", origin.get("role_id"))
            if not isinstance(role_id, str) or not ROLE_ID.fullmatch(role_id):
                return "agent_role_source_unavailable"
            if origin and (origin.get("module_id") != module_id or origin.get("source") != SKILL_SOURCE
                           or origin.get("role_id") != role_id):
                return "agent_role_source_unavailable"
        else:
            module_id = origin.get("module_id", repository.rsplit("/", 1)[-1])
            if (not isinstance(module_id, str) or not MODULE_ID.fullmatch(module_id)
                    or not _same_repository(repository, module_id)):
                return "agent_role_source_unavailable"
        now = self.current(verify=verify)
        issue = now.unavailable.get(module_id)
        if issue == "role_pin_mismatch":
            return "agent_role_source_changed"
        if issue == "role_source_removed":
            return "agent_role_source_removed"
        if issue and now.workspace and skill is None:
            try:
                (now.workspace / "modules" / module_id).lstat()
            except FileNotFoundError:
                return "agent_role_source_removed"
            except OSError:
                pass
        if issue or now.reason:
            return "agent_role_source_unavailable"
        expected_role = role_id if skill is not None else origin.get("role_id")
        matches = [r for r in now.roles if r["module_id"] == module_id and (
            r["role_id"] == expected_role if skill is not None or origin else r.get("prompt") == proof.get("prompt_path")
        )]
        if not matches:
            return "agent_role_source_removed"
        if not any(r.get("draft_available") for r in matches):
            return "agent_role_source_unavailable"
        for role in matches:
            if skill is not None and (role.get("skill_sha256") != proof.get("skill_sha256")
                                      or role.get("component_id") != proof.get("component_id")):
                continue
            if (role.get("repository") == repository and role["source_revision"] == proof["source_revision"]
                    and role.get("prompt") == proof.get("prompt_path") and role["draft_available"]
                    and hashlib.sha256(role["prompt_text"].encode()).hexdigest() == proof.get("prompt_sha256")):
                return None
        return "agent_role_source_changed"

    def resolve(self, draft: dict) -> dict:
        return self.current(verify=True)._resolve(draft)

    def _resolve(self, draft: dict) -> dict:
        if self.reason:
            raise HTTPException(503, self.reason)
        origin = _object_mapping(draft.get("module_role_origin"))
        if (draft.get("kind") != "role" or origin.get("schema") != ORIGIN_SCHEMA
                or origin.get("source") not in ("module_manifest_role", SKILL_SOURCE)
                or (origin.get("source") == SKILL_SOURCE and not origin.get("source_revision"))):
            raise HTTPException(422, "bound_module_role_required")
        role = next((
            item for item in self.roles
            if item.get("source", "module_manifest_role") == origin.get("source")
            and item["module_id"] == origin.get("module_id") and item["role_id"] == origin.get("role_id")
            and origin.get("source_revision") in (None, item["source_revision"])
        ), None)
        if not role or not role["draft_available"]:
            raise HTTPException(404, "module_role_not_bound")
        return role


def export_roles(library: RoleLibrary, output: Path) -> str:
    """Write the verified roles for a package without module checkouts. Return the SHA-256 of the file."""
    library = library.current(verify=True)
    if library.reason or library.unavailable or not library.roles:
        failed = ", ".join(f"{module_id}: {reason}" for module_id, reason in library.unavailable.items())
        raise RoleUnavailable(failed or library.reason or "role_library_empty")
    empty = ", ".join(role["id"] for role in library.roles if not role["draft_available"])
    if empty:
        raise RoleUnavailable(f"role_prompt_unreadable: {empty}")
    document = {"schema": ROLE_FILE_SCHEMA, "roles": library.roles}
    raw = (json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    output.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def read_role_file(path: Path | str, sha256: str) -> list[dict]:
    """The caller's SHA-256 vouches for the content, as it does for the GUI manifest."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise RoleUnavailable("role_file_unreadable") from exc
    if hashlib.sha256(raw).hexdigest() != sha256.strip().lower():
        raise RoleUnavailable("role_file_hash_mismatch")
    try:
        document = _read_document(raw)
    except (ValueError, RecursionError) as exc:
        raise RoleUnavailable("role_file_invalid") from exc
    roles = document.get("roles")
    if (
        document.get("schema") != ROLE_FILE_SCHEMA or not isinstance(roles, list) or not roles
        or not all(isinstance(role, dict) and ROLE_FIELDS <= role.keys() for role in roles)
    ):
        raise RoleUnavailable("role_file_invalid")
    return roles


def build_role_router(library: RoleLibrary) -> APIRouter:
    router = APIRouter()

    def require_device(request: Request) -> None:
        if request_device_id(request) is None:
            raise HTTPException(401, "device_credential_required")

    @router.get("/api/agenten/library")
    def get_library(request: Request) -> dict:
        require_device(request)
        current = library.current(verify=True)
        if current.reason:
            raise HTTPException(503, current.reason)
        return {
            "schema": LIBRARY_SCHEMA, "templates": current.roles, "prompt_agents": [], "chains": [],
            "state": "available", "unavailable_modules": current.unavailable, "draft_only": True,
            "role_socket_catalog": {"provider_sockets": {}},
        }

    return router
