# SPDX-License-Identifier: MIT
"""Verify and serve an immutable snapshot of the public GUI distribution."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

MANIFEST = "dist-manifest.json"
DIST_SCHEMA = "ellmos-system-gui.dist.v1"
# Match the adaptive installer's public GUI archive bounds.
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_DIST_BYTES = 64 * 1024 * 1024
MAX_FILES = 1000
HEX_40 = re.compile(r"[0-9a-f]{40}")
HEX_64 = re.compile(r"[0-9a-f]{64}")
RESERVED_ROOTS = {"api", "login", "logout", "register"}
WINDOWS_DEVICES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
}


class GuiDistError(ValueError):
    """A configured distribution cannot be safely served."""


@dataclass(frozen=True)
class VerifiedGuiDist:
    source_commit: str
    files: Mapping[str, bytes]
    manifest: bytes
    release_pin_verified: bool | None


def configured_gui_dist(value: Path | str | None) -> Path | None:
    selected = value if value is not None else os.environ.get("MILE201_GUI_DIST")
    return Path(selected).expanduser() if selected else None


def _safe_asset_name(name: str) -> bool:
    # Portable path restrictions from the adaptive installer's GUI consumer.
    parts = name.split("/")
    return (
        "\\" not in name
        and ":" not in name
        and name.casefold() != MANIFEST
        and parts[0].casefold() not in RESERVED_ROOTS
        and all(
            part not in {"", ".", ".."}
            and not part.endswith((".", " "))
            and not any(ord(char) < 32 for char in part)
            and part.split(".", 1)[0].upper() not in WINDOWS_DEVICES
            for part in parts
        )
    )


def _unique_json_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise GuiDistError("gui_dist_manifest_invalid")
        result[key] = value
    return result


def _regular_mode(path: Path) -> int:
    info = path.lstat()
    # Windows junctions and other reparse points must not become trusted paths.
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise GuiDistError("gui_dist_path_invalid")
    return info.st_mode


def _propagate_walk_error(error: OSError) -> None:
    raise error


def _list_files(root: Path) -> set[str]:
    found: set[str] = set()
    for directory, subdirs, filenames in os.walk(root, onerror=_propagate_walk_error):
        for entry in subdirs + filenames:
            path = Path(directory) / entry
            mode = _regular_mode(path)
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise GuiDistError("gui_dist_path_invalid")
            found.add(path.relative_to(root).as_posix())
            if len(found) > MAX_FILES + 1:
                raise GuiDistError("gui_dist_too_large")
    return found


def _read_bounded(path: Path, limit: int) -> bytes:
    if not stat.S_ISREG(_regular_mode(path)):
        raise GuiDistError("gui_dist_path_invalid")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise GuiDistError("gui_dist_too_large")
    return data


def verify_gui_dist(
    root: Path | None, *, expected_manifest_sha256: str | None = None,
) -> VerifiedGuiDist | None:
    """Compare the manifest to an optional independent pin, then verify every asset."""
    expected = expected_manifest_sha256
    if expected is None:
        expected = os.environ.get("MILE201_GUI_MANIFEST_SHA256")
    if expected is not None:
        if not isinstance(expected, str) or not HEX_64.fullmatch(expected.lower()):
            raise GuiDistError("gui_dist_manifest_pin_invalid")
        expected = expected.lower()
    if root is None:
        if expected is not None:
            raise GuiDistError("gui_dist_manifest_pin_without_dist")
        return None

    try:
        if not stat.S_ISDIR(_regular_mode(root)):
            raise GuiDistError("gui_dist_path_invalid")
        manifest_path = root / MANIFEST
        if not manifest_path.exists():
            raise GuiDistError("gui_dist_manifest_missing")
        manifest_bytes = _read_bounded(manifest_path, MAX_MANIFEST_BYTES)
        if expected is not None and sha256(manifest_bytes).hexdigest() != expected:
            raise GuiDistError("gui_dist_manifest_pin_mismatch")
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"), object_pairs_hook=_unique_json_object)
        except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise GuiDistError("gui_dist_manifest_invalid") from exc

        if not isinstance(manifest, dict) or manifest.get("schema") != DIST_SCHEMA:
            raise GuiDistError("gui_dist_manifest_invalid")
        commit, hashes = manifest.get("source_commit"), manifest.get("files")
        if (
            not isinstance(commit, str) or not HEX_40.fullmatch(commit)
            or not isinstance(hashes, dict) or "index.html" not in hashes
            or len(hashes) > MAX_FILES
            or len({name.casefold() for name in hashes}) != len(hashes)
            or any(
                not _safe_asset_name(name) or not isinstance(digest, str) or not HEX_64.fullmatch(digest)
                for name, digest in hashes.items()
            )
        ):
            raise GuiDistError("gui_dist_manifest_invalid")
        if _list_files(root) != (set(hashes) | {MANIFEST}):
            raise GuiDistError("gui_dist_file_set_mismatch")

        files: dict[str, bytes] = {}
        remaining = MAX_DIST_BYTES - len(manifest_bytes)
        for name, digest in hashes.items():
            data = _read_bounded(root / name, min(remaining, MAX_FILE_BYTES))
            if sha256(data).hexdigest() != digest:
                raise GuiDistError("gui_dist_asset_hash_mismatch")
            files[name] = data
            remaining -= len(data)
    except OSError as exc:
        raise GuiDistError("gui_dist_unreadable") from exc
    return VerifiedGuiDist(commit, MappingProxyType(files), manifest_bytes, True if expected is not None else None)
