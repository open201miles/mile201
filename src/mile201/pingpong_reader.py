"""Opt-in PingPong status only. The operator owns the local config, reader and sync tree."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from subprocess import DEVNULL, PIPE, run

from mile201.skill_registry import SKILL_REPOSITORY, SKILL_SOURCE

SOURCE = "skill:pingpong:pingpong"
REVISION = "dccfdd8a8f82979ee730ac968438f4f2b1bd1209"
READER_SHA = "50cf9486295f38264071257d396182a2005e4e9209d6a45b818b8eb894a0fdcd"
SKILL_SHA = "739e7cf7c2ff8d30f022827df361175667b11f7c3c10fedc63d15b850791ff67"
PROMPT_SHA = "75a0dc468aa36eb6e13a94cd3449c22063560aafe3446f1ab2fad919ff51df9c"


class Revoked(ValueError):
    """The operator's selection is no longer valid."""


def _path(value: str) -> Path:
    if not isinstance(value, str) or not value.isprintable() or value.startswith(("//", "\\\\")):
        raise Revoked
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or ":" in value[len(path.drive):]:
        raise Revoked
    return path


def _plain(path: Path, directory: bool = False):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)):
        raise Revoked
    return info


def _read(path: Path, limit: int) -> bytes:
    for folder in reversed(path.parents):
        _plain(folder, True)
    _plain(path)
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise Revoked
    return raw


def _unique(items):
    values = dict(items)
    if len(values) != len(items):
        raise Revoked
    return values


def _check_tree(root: Path) -> None:
    # The pinned check inspects state files and incoming calls. Bound the total input and
    # refuse linked entries before handing this operator-controlled tree to the subprocess.
    agents = root / "agents"
    for folder in (*reversed(agents.parents), agents, agents / "registry"):
        _plain(folder, True)
    remaining = 4 * 1024 * 1024
    for folder, patterns in ((agents, ("call-*-to-*.txt", "pull-*-to-*.txt")),
                             (agents / "registry", ("*.state.json",))):
        for index, entry in enumerate(folder.iterdir()):
            if index >= 4096:
                raise Revoked
            if any(entry.match(pattern) for pattern in patterns):
                remaining -= _plain(entry).st_size
                if remaining < 0:
                    raise Revoked


@dataclass(frozen=True, repr=False)
class PingPongReader:
    config: Path
    fingerprint: tuple[int, int, int, int, bytes]
    device: str
    blueprint_id: int
    profile_version: int
    blueprint_version: int
    slot: str
    sync_root: Path
    reader: Path

    @classmethod
    def load(cls, device: str, agent: int) -> PingPongReader | None:
        result = cls._configured(device, agent)
        if result is not None:
            try:
                result._program()
            except (OSError, ValueError):
                return None
        return result

    @classmethod
    def _configured(cls, device: str, agent: int) -> PingPongReader | None:
        try:
            config = _path(os.environ.get("MILE201_PINGPONG_READER_CONFIG", ""))
            raw = _read(config, 8192)
            data = json.loads(raw, object_pairs_hook=_unique)
            versions = ("blueprint_id", "profile_version", "blueprint_version")
            if (not isinstance(data, dict) or set(data) != {"device", *versions, "reader", "slot", "sync_root"}
                    or data["device"] != device or data["blueprint_id"] != agent
                    or any(type(data[k]) is not int or data[k] <= 0 for k in versions)
                    or not isinstance(data["slot"], str)
                    or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", data["slot"])):
                return None
            info = _plain(config)
            fingerprint = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, hashlib.sha256(raw).digest())
            return cls(config, fingerprint, device, agent, data["profile_version"],
                       data["blueprint_version"], data["slot"], _path(data["sync_root"]), _path(data["reader"]))
        except (OSError, ValueError, RecursionError, OverflowError):
            return None

    def _program(self) -> bytes:
        program = _read(self.reader, 128 * 1024)
        if hashlib.sha256(program).hexdigest() != READER_SHA:
            raise Revoked
        return program

    def verify_role(self, role: dict):
        if (role.get("source") != SKILL_SOURCE or role.get("repository") != SKILL_REPOSITORY
                or role.get("component_id") != "protocol:infrastructure:pingpong"
                or role.get("prompt") != "skills/infrastructure/pingpong/SKILL.en.md"
                or role.get("skill_sha256") != SKILL_SHA
                or hashlib.sha256(role["prompt_text"].encode()).hexdigest() != PROMPT_SHA):
            raise Revoked

    def summary(self) -> dict:
        return dict(profile_version=self.profile_version, blueprint_version=self.blueprint_version,
                    source_ref=SOURCE, revision=REVISION, provider="codex", mode="ListenSync", label="PingPong")

    def prepare(self):
        """Check the current installation, then bind immutable input before final authorization."""
        if self.load(self.device, self.blueprint_id) != self:
            raise Revoked
        try:
            program = self._program()
            _check_tree(self.sync_root)
        except (OSError, ValueError) as exc:
            raise Revoked from exc
        return partial(self._status, program)

    def verify_config(self):
        if self._configured(self.device, self.blueprint_id) != self:
            raise Revoked

    def _status(self, program: bytes, _instruction: str) -> str:
        result = run([sys.executable, "-I", "-B", "-", "check", "--slot", self.slot,
                      "--sync-root", str(self.sync_root), "--json"],
                     input=program, stdout=PIPE, stderr=DEVNULL, timeout=5, env={})
        report = json.loads(result.stdout)
        if report["slot"] != self.slot:
            raise ValueError
        return {(1, "idle"): "idle", (0, "call-for-me"): "pending"}[result.returncode, report["verdict"]]
