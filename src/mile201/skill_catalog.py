"""Public registry metadata for discovery only. No prompts, permissions or code."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from mile201.module_identity import validate_components
from mile201.roles import _installed_transaction, _plain, _read_document
from mile201.skill_registry import HASH, REGISTRY, SKILL_ID

SCHEMA = "mile201.public-skills.v1"
MAX_BYTES = 4 * 1024 * 1024


def _check(valid) -> None:
    if not valid:
        raise ValueError("unverified catalog")


def _contents(path: Path) -> bytes:
    _plain(path, directory=False)
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    _check(len(raw) <= MAX_BYTES)
    return raw


def _stamp(path: Path) -> tuple[int, ...]:
    _plain(path, directory=False)
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _label(value, limit: int) -> str:
    _check(isinstance(value, str) and value.strip() and len(value) <= limit)
    _check(not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", value))
    return value.strip()


def _project(item: dict) -> dict:
    _check(isinstance(item, dict))
    identity = {}
    for key in ("type", "category", "name"):
        value = item[key]
        _check(isinstance(value, str) and SKILL_ID.fullmatch(value))
        identity[key] = value
    expected = ":".join(identity.values())
    _check(item["id"] == expected)
    _check(item["status"] in ("active", "stable", "beta", "draft"))
    version = item["version"]
    _check(isinstance(version, str) and re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", version))
    locales = item["localizations"]
    _check(isinstance(locales, list) and len(locales) <= 64)
    translations = {}
    for localized in locales:
        _check(isinstance(localized, dict))
        lang = localized["language"]
        _check(isinstance(lang, str) and re.fullmatch(r"[a-z]{2,3}(?:-[a-zA-Z0-9]{2,8})?", lang))
        _check(lang.lower() not in translations)
        translations[lang.lower()] = {
            "title": _label(localized["title"], 180),
            "description": _label(localized["description"], 1600),
        }
    return {
        **identity, "id": expected, "version": version, "status": item["status"],
        "description": _label(item["description"], 1600), "translations": translations,
    }


def public_skill_catalog(workspace: Path, source: Path, registry: Path) -> dict:
    """Bind the public registry to the same deployment as the installed workspace."""
    paths = (workspace / "ocean.install.json", source, registry)
    initial = tuple(map(_stamp, paths))
    transaction = _installed_transaction(workspace)
    validate_components(transaction["components"])
    pins = transaction["source_pins"]
    _check(pins["status"] == "verified" and transaction["verify"]["all_ok"] is True)
    pin = pins["skills_registry"]
    source_bytes = _contents(source)
    _check(pin == _read_document(source_bytes)["skills_registry"])
    match = REGISTRY.fullmatch(pin["uri"])
    _check(match and HASH.fullmatch(pin["sha256"]))
    raw = _contents(registry)
    _check(hashlib.sha256(raw).hexdigest() == pin["sha256"])
    data = _read_document(raw)
    summary = data["summary"]
    rows = data["components"]
    _check(summary["schema_version"] == "public-catalog-v1")
    _check(isinstance(rows, list) and len(rows) <= 5000 and type(summary["component_count"]) is int)
    _check(len(rows) == summary["component_count"])
    entries = [_project(row) for row in rows]
    _check(len({row["name"] for row in entries}) == len(entries))
    # An update can replace the three inputs separately. Recheck in reverse order after projection.
    _check(_contents(registry) == raw and _contents(source) == source_bytes)
    _check(_installed_transaction(workspace) == transaction)
    _check(tuple(map(_stamp, paths)) == initial)
    return {
        "schema": SCHEMA, "authority": "none", "revision": match[1],
        "count": len(entries), "entries": entries,
    }
