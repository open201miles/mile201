"""Read the skill roles in a verified installation. No scanning, YAML or code execution."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

SKILL_REPOSITORY = "https://github.com/open201miles/skills"
SKILL_SOURCE = "skill_frontmatter_role"
SKILL_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,79}")
ROLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
REGISTRY = re.compile(r"repo://open201miles/skills@([a-f0-9]{40})/registry/components\.json")
HASH = re.compile(r"[0-9a-f]{64}")
LIMIT = 64 * 1024


def _check(value) -> None:
    if not value:
        raise ValueError("invalid skill role receipt")


def _parts(value: str) -> list[str]:
    _check(isinstance(value, str) and len(value) <= 512)
    parts = value.split("/")
    _check(all(re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}", part) and part not in {".", ".."} for part in parts))
    return parts


def _plain(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    _check((stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
           and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class _Changed(ValueError):
    pass


def _file(directory: Path, root: list[str], reference: str, expected: str) -> str:
    parts = _parts(reference)
    _check(parts[:len(root)] == root and len(parts) > len(root) and reference.lower().endswith((".txt", ".md")))
    _check(isinstance(expected, str) and HASH.fullmatch(expected))
    path = directory
    for part in parts[len(root):-1]:
        path /= part
        _plain(path, directory=True)
    path /= parts[-1]
    _plain(path, directory=False)
    with path.open("rb") as stream:
        raw = stream.read(2 * LIMIT + 1).replace(b"\r\n", b"\n")
    if len(raw) > LIMIT or hashlib.sha256(raw).hexdigest() != expected:
        raise _Changed
    _check(b"\0" not in raw and raw.strip())
    return raw.decode("utf-8").replace("\r", "\n")


def _templates(workspace: Path, component: dict, name: str, commit: str) -> list[dict]:
    detail = component["detail"]
    binding = detail["role_binding"]
    _check(component["status"] == "resolved" and detail["status"] == "active"
           and binding["schema"] == "mile201.installed-skill-roles.v1"
           and binding["repository"] == SKILL_REPOSITORY and binding["commit"] == commit)
    component_id = binding["component_id"]
    _check(isinstance(component_id, str) and component_id == detail["registry_id"])
    kind, category, local_name = component_id.split(":")
    _check(SKILL_ID.fullmatch(kind) and SKILL_ID.fullmatch(category)
           and category == detail["category"] and local_name == name)
    path = binding["path"]
    parts = _parts(path)
    _check(path == detail["path"] and parts[0] == "skills" and parts[-2:] == [name, "SKILL.md"])
    skill = workspace / "skills" / name
    _plain(skill.parent, directory=True)
    _plain(skill, directory=True)
    _file(skill, parts[:-1], path, binding["sha256"])
    roles = binding["roles"]
    _check(isinstance(roles, list) and 0 < len(roles) <= 64)
    result, seen = [], set()
    for role in roles:
        key = role["id"]
        _check(isinstance(key, str) and ROLE_ID.fullmatch(key) and key not in seen)
        seen.add(key)
        for field in ("modes", "providers"):
            items = role[field]
            _check(isinstance(items, list) and len(items) <= 32 and all(
                isinstance(s, str) and ROLE_ID.fullmatch(s) for s in items
            ) and len(set(items)) == len(items))
        for field, limit in (("label", 160), ("request", 4096)):
            text = role[field]
            _check(isinstance(text, str) and text.strip() and text.isprintable() and len(text) <= limit)
        prompt = _file(skill, parts[:-1], role["prompt"], role["prompt_sha256"])
        result.append({
            "id": f"skill:{name}:{key}", "source": SKILL_SOURCE, "origin": "frontmatter",
            "module_id": f"skill:{name}", "component_id": component_id, "skill_id": name, "role_id": key,
            "source_revision": commit, "repository": SKILL_REPOSITORY, "skill_sha256": binding["sha256"],
            "prompt_text": prompt, "draft_available": True,
            **{field: role[field] for field in ("label", "request", "prompt", "modes", "providers")},
        })
    return result


def skill_roles(workspace: Path, transaction: dict) -> tuple[list[dict], dict[str, str]]:
    """Use only the standard workspace target and one verified binding per active skill."""
    grouped: dict[str, list[dict]] = {}
    for component in transaction["components"]:
        if not isinstance(component, dict) or component.get("kind") != "skill":
            continue
        reference = component.get("ref")
        if isinstance(reference, str) and reference.startswith("skill:") and SKILL_ID.fullmatch(reference[6:]):
            grouped.setdefault(reference, []).append(component)
    templates, issues = [], {}
    for ref, entries in grouped.items():
        name = ref[6:]
        try:
            _check(len(entries) == 1)
            raw = transaction["skills_dir"]
            _check(isinstance(raw, str) and os.path.normcase(os.path.normpath(raw))
                   == os.path.normcase(str(workspace / "skills")))
            pins = transaction["source_pins"]
            _check(pins["status"] == "verified" and transaction["verify"]["all_ok"] is True)
            registry = pins["skills_registry"]
            match = REGISTRY.fullmatch(registry["uri"])
            _check(match and HASH.fullmatch(registry["sha256"]))
            actions = [item["action"] for item in transaction["activate"] if item.get("ref") == ref]
            _check(len(actions) == 1 and actions[0] in ("activated", "skipped-already-present", "skipped-exists"))
            detail = entries[0]["detail"]
            # The installer only emits a separate status on failure. A stale
            # binding must not override that marker, even if its files survive.
            _check(isinstance(detail, dict) and "role_binding_status" not in detail)
            if "role_binding" not in detail:
                continue
            templates.extend(_templates(workspace, entries[0], name, match[1]))
        except FileNotFoundError:
            issues[ref] = "role_source_removed"
        except _Changed:
            issues[ref] = "role_pin_mismatch"
        except (ValueError, KeyError, TypeError, OSError, AttributeError):
            issues[ref] = "role_source_unavailable"
    return templates, issues
